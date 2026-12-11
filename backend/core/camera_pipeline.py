"""Pipeline xử lý ảnh thống nhất cho 4 phân hệ Camera của KHON168.

Dùng chung hạ tầng tải ảnh an toàn (chống SSRF), chuẩn hóa PNG sạch metadata,
Effect Pipeline (``effects`` + ``intensity``) và lưu trữ TTL; nhưng tách biệt hoàn toàn
logic xử lý theo từng chế độ:
- ``standard_camera``: Chuẩn hóa ảnh chụp thường, xóa EXIF/GPS (tùy chọn áp hiệu ứng nhẹ).
- ``digicam``: Bộ lọc màu, DigiCam & Effect Pipeline cục bộ (``processing: "filter"``).
- ``ai_camera``: Tạo/biến đổi ảnh bằng AI thực sự (``processing: "ai"``), hỗ trợ hậu kỳ qua Effect Pipeline.
- ``photobooth``: Ghép nhiều ảnh theo khung/overlay (``processing: "photobooth"``), hỗ trợ hậu kỳ qua Effect Pipeline.
"""
from __future__ import annotations

import io
from dataclasses import dataclass

from PIL import Image, ImageOps

from core import ai_providers, filters, looks, net
from core.catalog import get_ai_prompt
from core.composition import CompositionError, compose_images
from core.storage import image_type

MAX_IMAGE_BYTES = 10 * 1024 * 1024
MAX_PIXELS = 25_000_000


class PipelineError(Exception):
    """Lỗi chuẩn hóa trong pipeline xử lý Camera."""

    def __init__(self, status: int, code: str, message: str):
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message


@dataclass(frozen=True)
class ProcessResult:
    """Kết quả đầu ra thống nhất từ pipeline xử lý ảnh."""

    data: bytes
    mime: str
    mode: str
    processing: str
    meta: dict


def download_sources(
    source_urls: list[str],
    allowed_hosts: tuple[str, ...],
    download_timeout: float = 8.0,
) -> list[tuple[bytes, str]]:
    """Tải và kiểm tra định dạng ảnh đầu vào (tái sử dụng nếu trùng URL trong cùng request)."""
    images: list[tuple[bytes, str]] = []
    downloaded: dict[str, tuple[bytes, str]] = {}
    for url_str in source_urls:
        if url_str not in downloaded:
            try:
                validated = net.validate_input_url(
                    url_str, allowed_hosts, timeout=min(3.0, download_timeout)
                )
                data, mime = net.download_image(
                    validated, max_bytes=MAX_IMAGE_BYTES, timeout=download_timeout
                )
            except net.DownloadError as exc:
                status = 502 if exc.code == "image_download_failed" else 400
                raise PipelineError(status, exc.code, str(exc)) from exc
            if image_type(data) != mime:
                raise PipelineError(415, "invalid_image", "Ảnh đầu vào không đúng định dạng hỗ trợ.")
            downloaded[url_str] = (data, mime)
        images.append(downloaded[url_str])
    return images


def normalize_standard_photo(raw: bytes) -> bytes:
    """Chuẩn hóa ảnh từ Camera thông thường: xoay theo EXIF, xóa GPS/EXIF, xuất PNG."""
    try:
        with Image.open(io.BytesIO(raw)) as im:
            if im.width * im.height > MAX_PIXELS or im.width < 1 or im.height < 1:
                raise ValueError("Kích thước pixel vượt giới hạn.")
            oriented = ImageOps.exif_transpose(im)
            try:
                out = io.BytesIO()
                oriented.convert("RGBA").save(out, format="PNG")
                data = out.getvalue()
            finally:
                if oriented is not im:
                    oriented.close()
    except Exception as exc:
        raise PipelineError(415, "invalid_image", "Ảnh đầu vào không hợp lệ.") from exc
    if len(data) > MAX_IMAGE_BYTES:
        raise PipelineError(413, "image_too_large", "Ảnh sau chuẩn hóa vượt quá giới hạn dung lượng.")
    return data


def _apply_optional_effects(data: bytes, effects: list | None) -> tuple[bytes, int]:
    """Áp dụng Effect Pipeline nếu người dùng truyền danh sách ``effects``."""
    if not effects:
        return data, 0
    try:
        out = filters.apply_pipeline(data, effects)
        return out, len(effects)
    except filters.FilterError as exc:
        raise PipelineError(400, "filter_failed", str(exc)) from exc


def process_camera_request(
    *,
    mode: str,
    source_urls: list[str],
    allowed_hosts: tuple[str, ...],
    preset_id: str | None = None,
    effect_id: str | None = None,
    effects: list | None = None,
    intensity: float = 1.0,
    prompt: str | None = None,
    preferred_provider: str | None = None,
    download_timeout: float = 8.0,
    ai_deadline_seconds: float = 40.0,
) -> ProcessResult:
    """Điều phối xử lý ảnh theo đúng phân hệ ``mode`` và kết hợp Effect Pipeline khi cần."""
    clean_mode = (mode or "").strip().lower()
    if clean_mode not in ("standard_camera", "digicam", "ai_camera", "photobooth"):
        raise PipelineError(400, "invalid_mode", f"Chế độ '{mode}' không hợp lệ.")

    images = download_sources(source_urls, allowed_hosts, download_timeout=download_timeout)

    if clean_mode == "standard_camera":
        if len(images) != 1:
            raise PipelineError(400, "invalid_source_count", "Camera thông thường chỉ nhận 1 ảnh.")
        out = normalize_standard_photo(images[0][0])
        pipeline_steps = effects if effects else ([{"id": effect_id, "intensity": intensity}] if effect_id else None)
        out, applied_count = _apply_optional_effects(out, pipeline_steps)
        return ProcessResult(
            data=out,
            mime="image/png",
            mode="standard_camera",
            processing="camera",
            meta={"sourceImageCount": 1, "appliedEffects": applied_count},
        )

    if clean_mode == "digicam":
        if len(images) != 1:
            raise PipelineError(400, "invalid_source_count", "DigiCam chỉ nhận 1 ảnh.")
        if effects:
            out, applied_count = _apply_optional_effects(images[0][0], effects)
            return ProcessResult(
                data=out,
                mime="image/png",
                mode="digicam",
                processing="filter",
                meta={"appliedEffects": applied_count, "sourceImageCount": 1},
            )
        target_id = effect_id or preset_id or ""
        if target_id not in filters.LOCAL_FILTERS:
            raise PipelineError(400, "unknown_digicam_effect", f"Hiệu ứng DigiCam '{target_id}' không tồn tại.")
        try:
            out = filters.apply_local_filter(images[0][0], target_id, intensity=intensity)
        except filters.FilterError as exc:
            raise PipelineError(400, "filter_failed", str(exc)) from exc
        return ProcessResult(
            data=out,
            mime="image/png",
            mode="digicam",
            processing="filter",
            meta={"effectId": target_id, "intensity": intensity, "sourceImageCount": 1},
        )

    if clean_mode == "photobooth":
        target_preset = preset_id or effect_id or ""
        try:
            out, mime, meta = compose_images(images, target_preset)
        except CompositionError as exc:
            raise PipelineError(exc.status, exc.code, exc.message) from exc
        out, applied_count = _apply_optional_effects(out, effects)
        return ProcessResult(
            data=out,
            mime=mime,
            mode="photobooth",
            processing="photobooth",
            meta={"presetId": target_preset, "appliedEffects": applied_count, **meta},
        )

    # clean_mode == "ai_camera"
    if len(images) != 1:
        raise PipelineError(400, "invalid_source_count", "AI Camera chỉ xử lý 1 ảnh mỗi lượt.")
    target_effect = effect_id or preset_id
    resolved_prompt = (prompt or "").strip()
    if not resolved_prompt and target_effect:
        resolved_prompt = get_ai_prompt(target_effect) or ""
    if not resolved_prompt or len(resolved_prompt) > 4096:
        raise PipelineError(400, "invalid_input", "Cần truyền prompt hoặc effectId AI hợp lệ.")
    catalog_effect = target_effect if (target_effect and get_ai_prompt(target_effect)) else None
    if looks.is_custom_prompt(resolved_prompt, catalog_effect):
        resolved_prompt = looks.wrap_custom_prompt(resolved_prompt)

    try:
        out, used_provider = ai_providers.edit_image_with_ai(
            images[0],
            resolved_prompt,
            preferred_provider=preferred_provider,
            deadline_seconds=ai_deadline_seconds,
        )
    except ai_providers.ProviderError as exc:
        status_map = {
            "ai_not_configured": 503,
            "invalid_provider": 400,
            "provider_rate_limited": 429,
            "generation_blocked": 422,
        }
        raise PipelineError(status_map.get(exc.code, 502), exc.code, str(exc)) from exc

    out, applied_count = _apply_optional_effects(out, effects)
    return ProcessResult(
        data=out,
        mime="image/png",
        mode="ai_camera",
        processing="ai",
        meta={"provider": used_provider, "effectId": target_effect, "appliedEffects": applied_count, "sourceImageCount": 1},
    )
