"""Tiện ích Bói Toán (miễn phí, cục bộ) và Giải Bài Tập (AI Gemini) cho KHON168.

- ``fx_boi_toan`` / ``fx_boi_tinh_duyen`` / ``fx_boi_tai_loc`` / ``fx_boi_hoc_hanh``:
  Vẽ thẻ quẻ bói ngẫu nhiên trực tiếp lên ảnh bằng Pillow, không tốn API key AI.
- ``ai_giai_bai``:
  Gửi ảnh bài tập tới Gemini text/vision model để đọc đề và vẽ lời giải ngắn gọn
  lên thẻ dán trên ảnh; nếu không thấy đề bài sẽ ghi rõ thay vì bịa đáp án.
"""
from __future__ import annotations

import base64
import io
import json
import os
import secrets
import textwrap
import urllib.error
import urllib.request
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont, ImageOps

MAX_SIDE = 1080
HOMEWORK_ID = "ai_giai_bai"

FORTUNE_PRESETS: dict[str, str] = {
    "fx_boi_toan": "Quẻ Bói Hôm Nay",
    "fx_boi_tinh_duyen": "Quẻ Tình Duyên",
    "fx_boi_tai_loc": "Quẻ Tài Lộc",
    "fx_boi_hoc_hanh": "Quẻ Học Hành & Thi Cử",
}

_FORTUNES: dict[str, list[tuple[str, str]]] = {
    "fx_boi_tinh_duyen": [
        ("Đào Hoa Nở Rộ", "Hôm nay có tín hiệu bật đèn xanh từ người bạn để ý. Cứ chủ động nhắn một câu nhé!"),
        ("Bình Yên Đáng Giá", "Tình cảm hiện tại cần thêm một chút lắng nghe. Đừng suy diễn quá nhiều."),
        ("Duyên Tới Bất Ngờ", "Có thể gặp lại người quen cũ hoặc nhận được lời khen bất ngờ trong ngày."),
        ("Tự Yêu Bản Thân", "Khoan vội tìm ai, hôm nay năng lượng đẹp nhất thuộc về chính bạn."),
    ],
    "fx_boi_tai_loc": [
        ("Lộc Nhỏ Gõ Cửa", "Có khoản thu bất ngờ hoặc được mời ăn uống miễn phí. Giữ tâm thế vui vẻ nhé!"),
        ("Giữ Chặt Hầu Bao", "Cẩn thận chốt đơn lúc khuya! Hôm nay hợp tiết kiệm hơn là chi tiêu mạnh."),
        ("Quý Nhân Phù Trợ", "Việc tưởng bế tắc sẽ có người gợi ý đúng hướng giúp bạn tiết kiệm công sức."),
        ("Thuận Buồm Xuôi Gió", "Kế hoạch đang đi đúng quỹ đạo, cứ kiên trì thêm một nhịp sẽ thấy kết quả."),
    ],
    "fx_boi_hoc_hanh": [
        ("Trí Nhớ Siêu Phàm", "Hôm nay đầu óc cực sáng, học 1 hiểu 2 — tranh thủ ôn phần khó nhất đi!"),
        ("Qua Môn Ngoạn Mục", "Đừng bỏ cuộc phút chót, phần bạn vừa xem lại rất dễ trúng tủ đấy."),
        ("Cần Nghỉ Ngơi Nhẹ", "Não đang hơi quá tải, nghỉ 15 phút uống nước rồi quay lại sẽ hiệu quả hơn."),
        ("Tập Trung Cao Độ", "Tắt thông báo 45 phút là xong gọn bài tập hôm nay ngay."),
    ],
    "fx_boi_toan": [
        ("Đại Cát", "Mọi việc hôm nay trôi chảy bất ngờ. Cứ mạnh dạn thử điều bạn đang phân vân."),
        ("Trung Cát", "Một ngày nhẹ nhàng, không biến cố lớn. Hợp để gặp bạn bè và nạp năng lượng."),
        ("Tiểu Cát", "Có chút thử thách nhỏ buổi đầu nhưng cuối ngày sẽ mỉm cười nhẹ nhõm."),
        ("Tín Hiệu Vũ Trụ", "Điều bạn mong chờ đang đến gần hơn bạn nghĩ — giữ tinh thần tích cực nhé!"),
    ],
}

_LUCKY_COLORS = ["Vàng Kim", "Xanh Mint", "Hồng Pastel", "Trắng Sữa", "Xanh Dương", "Tím Lavender"]


class FortuneError(Exception):
    """Lỗi khi xử lý Bói Toán hoặc Giải Bài Tập."""

    def __init__(self, code: str, message: str = "", status: int = 400):
        super().__init__(message or code)
        self.code = code
        self.message = message or code
        self.status = status


def _load_font(size: int) -> ImageFont.ImageFont | ImageFont.FreeTypeFont:
    candidates = [
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
        "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
        "C:/Windows/Fonts/segoeui.ttf",
        "C:/Windows/Fonts/arial.ttf",
    ]
    for path in candidates:
        if Path(path).is_file():
            try:
                return ImageFont.truetype(path, size)
            except OSError:
                continue
    return ImageFont.load_default()


def _prepare_canvas(image_bytes: bytes) -> Image.Image:
    with Image.open(io.BytesIO(image_bytes)) as im:
        if im.width * im.height > 25_000_000:
            raise FortuneError("image_too_large", "Ảnh vượt quá kích thước cho phép.", 400)
        rgb = ImageOps.exif_transpose(im).convert("RGBA")
        rgb.thumbnail((MAX_SIDE, MAX_SIDE), Image.Resampling.LANCZOS)
        return rgb


def _draw_card(base: Image.Image, header: str, title: str, body_lines: list[str], footer: str) -> bytes:
    w, h = base.size
    overlay = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    draw = ImageDraw.Draw(overlay, "RGBA")

    margin_x = max(24, int(w * 0.06))
    card_w = w - margin_x * 2
    font_hdr = _load_font(max(16, int(w * 0.028)))
    font_ttl = _load_font(max(22, int(w * 0.042)))
    font_body = _load_font(max(16, int(w * 0.029)))
    font_ftr = _load_font(max(14, int(w * 0.024)))

    max_chars = max(24, int(card_w / max(10, int(w * 0.017))))
    wrapped: list[str] = []
    for line in body_lines:
        parts = textwrap.wrap(line.strip(), width=max_chars) or [""]
        wrapped.extend(parts)
    wrapped = wrapped[:10]

    line_h = max(22, int(w * 0.038))
    pad = max(18, int(w * 0.035))
    card_h = pad * 2 + line_h * (3 + len(wrapped))
    card_h = min(card_h, int(h * 0.72))
    y0 = max(20, h - card_h - max(24, int(h * 0.05)))
    x0, x1, y1 = margin_x, w - margin_x, y0 + card_h

    draw.rounded_rectangle([(x0, y0), (x1, y1)], radius=24, fill=(14, 18, 30, 215), outline=(245, 196, 81, 235), width=3)

    cy = y0 + pad
    draw.text((x0 + pad, cy), header, fill=(245, 196, 81, 255), font=font_hdr)
    cy += int(line_h * 1.1)
    draw.text((x0 + pad, cy), title, fill=(255, 255, 255, 255), font=font_ttl)
    cy += int(line_h * 1.35)
    for ln in wrapped:
        if cy + line_h > y1 - pad - line_h:
            break
        draw.text((x0 + pad, cy), ln, fill=(226, 232, 240, 255), font=font_body)
        cy += line_h
    draw.text((x0 + pad, y1 - pad - int(line_h * 0.85)), footer, fill=(148, 163, 184, 255), font=font_ftr)

    merged = Image.alpha_composite(base, overlay).convert("RGB")
    out = io.BytesIO()
    merged.save(out, format="PNG")
    return out.getvalue()


def render_fortune_card(image_bytes: bytes, preset_id: str) -> bytes:
    """Vẽ thẻ quẻ bói ngẫu nhiên lên ảnh hoàn toàn cục bộ (miễn phí)."""
    canvas = _prepare_canvas(image_bytes)
    pool = _FORTUNES.get(preset_id, _FORTUNES["fx_boi_toan"])
    title, desc = secrets.choice(pool)
    lucky_num = secrets.randbelow(90) + 10
    lucky_color = secrets.choice(_LUCKY_COLORS)
    header = FORTUNE_PRESETS.get(preset_id, "Quẻ Bói Hôm Nay")
    footer = f"Số may mắn: {lucky_num}  •  Màu hợp: {lucky_color}  •  KHON168"
    return _draw_card(canvas, header, title, [desc], footer)


def _ask_gemini_homework(image_bytes: bytes, mime: str, api_key: str) -> str:
    model = os.getenv("GEMINI_TEXT_MODEL", "gemini-2.5-flash").strip() or "gemini-2.5-flash"
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={api_key}"
    prompt = (
        "Hãy nhìn vào ảnh này. Nếu có đề bài tập (Toán, Lý, Hóa, Anh, Văn, Tin...), "
        "hãy giải thật ngắn gọn, rõ ràng bằng tiếng Việt (tối đa 6 dòng, mỗi dòng ngắn). "
        "Nếu trong ảnh KHÔNG có đề bài tập rõ ràng, chỉ trả lời đúng câu: "
        "'Không tìm thấy đề bài trong ảnh.'"
    )
    payload = {
        "contents": [
            {
                "parts": [
                    {"text": prompt},
                    {"inlineData": {"mimeType": mime or "image/jpeg", "data": base64.b64encode(image_bytes).decode("ascii")}},
                ]
            }
        ],
        "generationConfig": {"temperature": 0.2, "maxOutputTokens": 320},
    }
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=25) as resp:
            data = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        if exc.code == 429:
            raise FortuneError("provider_rate_limited", "Gemini đang hết quota tạm thời.", 429) from exc
        raise FortuneError("ai_provider_failed", f"Gemini trả mã lỗi {exc.code}.", 502) from exc
    except Exception as exc:
        raise FortuneError("ai_provider_failed", "Không thể kết nối Gemini để giải bài.", 502) from exc

    candidates = data.get("candidates") or []
    parts = (candidates[0].get("content") or {}).get("parts") or [] if candidates else []
    text = " ".join(str(p.get("text", "")).strip() for p in parts if isinstance(p, dict)).strip()
    if not text:
        raise FortuneError("generation_blocked", "Không nhận được lời giải từ Gemini.", 422)
    return text


def solve_homework_on_image(image_bytes: bytes, mime: str = "image/jpeg") -> bytes:
    """Đọc đề bài trong ảnh bằng Gemini và vẽ lời giải lên thẻ dán trên ảnh."""
    api_key = os.getenv("GEMINI_API_KEY", "").strip()
    if not api_key:
        raise FortuneError("ai_not_configured", "Chưa cấu hình GEMINI_API_KEY để giải bài tập.", 503)
    canvas = _prepare_canvas(image_bytes)
    answer = _ask_gemini_homework(image_bytes, mime, api_key)
    lines = [ln.strip() for ln in answer.splitlines() if ln.strip()]
    return _draw_card(canvas, "AI Giải Bài Tập", "Gợi ý lời giải", lines, "KHON168 • Gemini Vision")
