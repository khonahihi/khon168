"""Bộ điều hợp nhà cung cấp AI (Cloudflare Workers AI & Google Gemini) cho KHON168.

Tất cả khóa API (``CF_ACCOUNT_ID``, ``CF_API_TOKEN``, ``GEMINI_API_KEY``) chỉ được
đọc từ biến môi trường, tuyệt đối không hardcode, không ghi log và không trả ra API.
Hỗ trợ chọn provider qua biến môi trường ``AI_PROVIDER`` (``auto``, ``cloudflare``,
``gemini``, ``none``) hoặc chỉ định theo từng request nếu được cấu hình.
"""
from __future__ import annotations

import base64
import io
import json
import os
import re
import secrets
import ssl
import time
import urllib.error
import urllib.request
from dataclasses import dataclass

from PIL import Image, ImageOps

CF_HOST = "api.cloudflare.com"
GENAI_HOST = "generativelanguage.googleapis.com"
CF_ACCOUNT_RE = re.compile(r"[a-f0-9]{32}")
CF_MODEL_RE = re.compile(r"@cf/[a-z0-9._/-]{1,100}")
GEMINI_MODEL_RE = re.compile(r"[A-Za-z0-9._-]{1,100}")
CF_MAX_SIDE = 768
MAX_PIXELS = 25_000_000
MAX_OUTPUT_BYTES = 10 * 1024 * 1024


class ProviderError(Exception):
    """Lỗi từ nhà cung cấp AI (hết quota, chặn an toàn, timeout, chưa cấu hình)."""

    def __init__(self, code: str, message: str = ""):
        super().__init__(message or code)
        self.code = code


@dataclass(frozen=True)
class AIConfig:
    """Cấu hình AI đọc động từ biến môi trường."""

    mode: str  # auto | cloudflare | gemini | none
    cf_account_id: str
    cf_api_token: str
    cf_image_model: str
    cf_image_field: str
    gemini_api_key: str
    gemini_image_models: tuple[str, ...]
    vexon_api_key: str = ""
    vexon_base_url: str = "https://api.vexonshop.shop"
    vexon_image_model: str = "gemini-2.5-flash-image"

    @classmethod
    def from_env(cls) -> "AIConfig":
        mode = os.getenv("AI_PROVIDER", "auto").strip().lower() or "auto"
        if mode not in ("auto", "cloudflare", "gemini", "vexon", "none"):
            mode = "auto"
        gemini_models = tuple(
            m.strip()
            for m in os.getenv("GEMINI_IMAGE_MODEL", "gemini-2.5-flash-image").split(",")
            if m.strip()
        )
        return cls(
            mode=mode,
            cf_account_id=os.getenv("CF_ACCOUNT_ID", "").strip().lower(),
            cf_api_token=os.getenv("CF_API_TOKEN", "").strip(),
            cf_image_model=os.getenv("CF_IMAGE_MODEL", "@cf/black-forest-labs/flux-2-klein-4b").strip(),
            cf_image_field=os.getenv("CF_IMAGE_FIELD", "input_image_0").strip() or "input_image_0",
            gemini_api_key=os.getenv("GEMINI_API_KEY", "").strip(),
            gemini_image_models=gemini_models or ("gemini-2.5-flash-image",),
            vexon_api_key=os.getenv("VEXON_API_KEY", "").strip(),
            vexon_base_url=os.getenv("VEXON_BASE_URL", "https://api.vexonshop.shop").strip().rstrip("/"),
            vexon_image_model=os.getenv("VEXON_IMAGE_MODEL", "gemini-2.5-flash-image").strip() or "gemini-2.5-flash-image",
        )

    def available_providers(self) -> list[str]:
        """Danh sách các provider AI đã đủ cấu hình và được phép chạy."""
        if self.mode == "none":
            return []
        avail: list[str] = []
        cf_ready = bool(self.cf_account_id and self.cf_api_token)
        gem_ready = bool(self.gemini_api_key)
        vexon_ready = bool(self.vexon_api_key and self.vexon_base_url.startswith("https://"))
        if self.mode == "cloudflare":
            return ["cloudflare"] if cf_ready else []
        if self.mode == "gemini":
            return ["gemini"] if gem_ready else []
        if self.mode == "vexon":
            return ["vexon"] if vexon_ready else []
        if cf_ready:
            avail.append("cloudflare")
        if gem_ready:
            avail.append("gemini")
        if vexon_ready:
            avail.append("vexon")
        return avail


def _no_redirect_opener():
    class _NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, *args, **kwargs):
            return None

    return urllib.request.build_opener(
        _NoRedirect, urllib.request.HTTPSHandler(context=ssl.create_default_context())
    )


def _prepare_cf_jpeg(data: bytes) -> tuple[bytes, int, int]:
    """Chuẩn hóa ảnh đầu vào cho Workers AI (kích thước chia hết cho 16, tối đa 768px)."""
    with Image.open(io.BytesIO(data)) as raw_im:
        img = ImageOps.exif_transpose(raw_im).convert("RGB")
    img.thumbnail((CF_MAX_SIDE, CF_MAX_SIDE))
    w = max(256, img.width // 16 * 16)
    h = max(256, img.height // 16 * 16)
    img = img.resize((w, h), Image.Resampling.LANCZOS)
    buf = io.BytesIO()
    img.save(buf, "JPEG", quality=90)
    return buf.getvalue(), w, h


def _multipart(fields: dict[str, str], files: dict[str, tuple[str, bytes, str]]) -> tuple[bytes, str]:
    boundary = "----khon168" + secrets.token_hex(12)
    out = io.BytesIO()
    for k, v in fields.items():
        out.write(f'--{boundary}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n{v}\r\n'.encode())
    for k, (fname, content, ctype) in files.items():
        out.write(
            f'--{boundary}\r\nContent-Disposition: form-data; name="{k}"; filename="{fname}"\r\n'
            f"Content-Type: {ctype}\r\n\r\n".encode()
        )
        out.write(content)
        out.write(b"\r\n")
    out.write(f"--{boundary}--\r\n".encode())
    return out.getvalue(), f"multipart/form-data; boundary={boundary}"


def _cf_errors(raw: bytes) -> str:
    try:
        errs = json.loads(raw).get("errors") or []
        return "; ".join(f"{e.get('code', '')} {e.get('message', '')}".strip() for e in errs)[:240]
    except Exception:
        return ""


def call_cloudflare_edit(
    account_id: str,
    token: str,
    model: str,
    image: tuple[bytes, str],
    prompt: str,
    *,
    image_field: str = "input_image_0",
    timeout: float = 45,
    max_output_bytes: int = 12 * 1024 * 1024,
) -> tuple[bytes, str]:
    """Gọi Cloudflare Workers AI REST API để biến đổi ảnh theo prompt."""
    if not CF_ACCOUNT_RE.fullmatch(account_id or ""):
        raise ProviderError("provider_rejected_request", "CF_ACCOUNT_ID không đúng định dạng 32 ký tự hex.")
    if not CF_MODEL_RE.fullmatch(model or ""):
        raise ProviderError("provider_rejected_request", "Tên model Cloudflare Workers AI không hợp lệ.")
    try:
        jpeg, w, h = _prepare_cf_jpeg(image[0])
    except Exception as exc:
        raise ProviderError("provider_rejected_request", "Không thể chuẩn hóa ảnh đầu vào cho Workers AI.") from exc

    if "img2img" in model.lower():
        body = json.dumps({"prompt": prompt[:2048], "image": list(jpeg)}).encode("utf-8")
        ctype = "application/json"
    else:
        body, ctype = _multipart(
            {"prompt": prompt[:2048], "width": str(w), "height": str(h)},
            {image_field: ("input.jpg", jpeg, "image/jpeg")},
        )
    req = urllib.request.Request(
        f"https://{CF_HOST}/client/v4/accounts/{account_id}/ai/run/{model}",
        data=body,
        headers={"Authorization": f"Bearer {token}", "Content-Type": ctype},
        method="POST",
    )
    try:
        with _no_redirect_opener().open(req, timeout=timeout) as res:
            res_type = (res.headers.get("Content-Type") or "").lower()
            raw = res.read(max_output_bytes + 65536)
    except urllib.error.HTTPError as exc:
        detail = f"cloudflare {model}: HTTP {exc.code} {_cf_errors(exc.read(65536))}".strip()
        low = detail.lower()
        if exc.code == 429 or "allocation" in low or "limit" in low or "quota" in low:
            raise ProviderError("provider_rate_limited", "Cloudflare Workers AI đã chạm giới hạn/quota. " + detail)
        if "nsfw" in low or "safety" in low or "flagged" in low:
            raise ProviderError("generation_blocked", "Nội dung bị chặn bởi bộ lọc an toàn. " + detail)
        raise ProviderError("provider_rejected_request", "Cloudflare Workers AI từ chối yêu cầu. " + detail)
    except Exception as exc:
        raise ProviderError("provider_unavailable", f"cloudflare: {type(exc).__name__}") from exc

    if res_type.startswith("image/"):
        out = raw
    else:
        try:
            result = json.loads(raw)
            res_obj = result.get("result") if isinstance(result.get("result"), dict) else {}
            b64 = res_obj.get("image") or result.get("image")
            if not b64 and isinstance(res_obj.get("images"), list) and res_obj["images"]:
                first = res_obj["images"][0]
                b64 = first.get("image") if isinstance(first, dict) else first
            out = base64.b64decode(b64, validate=True) if isinstance(b64, str) and b64 else b""
        except Exception as exc:
            raise ProviderError("invalid_provider_response", "Phản hồi từ Cloudflare Workers AI không đọc được.") from exc
    if not out or len(out) > max_output_bytes:
        raise ProviderError("invalid_generated_image", "Cloudflare Workers AI trả về ảnh không hợp lệ.")
    return out, "image/png"


def call_gemini_edit(
    api_key: str,
    model: str,
    image: tuple[bytes, str],
    prompt: str,
    *,
    reference_image: tuple[bytes, str] | None = None,
    timeout: float = 45,
    max_output_bytes: int = 12 * 1024 * 1024,
) -> tuple[bytes, str]:
    """Gọi Google Gemini API (generateContent) để chỉnh sửa ảnh theo prompt (hỗ trợ ảnh tham chiếu)."""
    data, mime = image
    if not GEMINI_MODEL_RE.fullmatch(model or ""):
        raise ProviderError("provider_rejected_request", "Tên model Gemini không hợp lệ.")
    parts: list[dict] = [
        {"text": prompt},
        {"inline_data": {"mime_type": mime, "data": base64.b64encode(data).decode("ascii")}},
    ]
    if reference_image is not None:
        ref_data, ref_mime = reference_image
        parts.append({"inline_data": {"mime_type": ref_mime, "data": base64.b64encode(ref_data).decode("ascii")}})
    payload = {
        "contents": [
            {
                "role": "user",
                "parts": parts,
            }
        ],
        "generationConfig": {"responseModalities": ["TEXT", "IMAGE"], "temperature": 0.4},
        "safetySettings": [],
    }
    req = urllib.request.Request(
        f"https://{GENAI_HOST}/v1beta/models/{model}:generateContent",
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json", "x-goog-api-key": api_key},
        method="POST",
    )
    try:
        with _no_redirect_opener().open(req, timeout=timeout) as res:
            raw_body = res.read(max_output_bytes + 4096)
            result = json.loads(raw_body)
    except urllib.error.HTTPError as exc:
        try:
            err = json.loads(exc.read(65536)).get("error", {})
            status = err.get("status", "")
            msg = (err.get("message") or "").lower()
        except Exception:
            status, msg = "", ""
        detail = f"{model}: HTTP {exc.code} {status} {msg[:180]}".strip()
        if exc.code == 429 or status == "RESOURCE_EXHAUSTED":
            raise ProviderError("provider_rate_limited", "Gemini đã chạm giới hạn quota. " + detail)
        if "safety" in msg or "blocked" in msg or (status == "PERMISSION_DENIED" and "policy" in msg):
            raise ProviderError("generation_blocked", "Nội dung bị chặn bởi bộ lọc an toàn Gemini.")
        raise ProviderError("provider_rejected_request", "Gemini từ chối yêu cầu. " + detail)
    except Exception as exc:
        raise ProviderError("provider_unavailable", str(exc)) from exc

    if result.get("promptFeedback", {}).get("blockReason"):
        raise ProviderError("generation_blocked", "Nội dung bị chặn bởi bộ lọc an toàn Gemini.")

    for cand in result.get("candidates", []):
        if cand.get("finishReason") in ("SAFETY", "PROHIBITED_CONTENT", "BLOCKLIST"):
            raise ProviderError("generation_blocked", "Nội dung bị chặn bởi bộ lọc an toàn Gemini.")
        for part in cand.get("content", {}).get("parts", []):
            inline = part.get("inline_data") or part.get("inlineData")
            if inline and inline.get("data"):
                try:
                    raw = base64.b64decode(inline["data"], validate=True)
                except Exception as exc:
                    raise ProviderError("invalid_provider_response", "Dữ liệu base64 từ Gemini không hợp lệ.") from exc
                if not raw or len(raw) > max_output_bytes:
                    raise ProviderError("invalid_generated_image", "Ảnh từ Gemini rỗng hoặc quá lớn.")
                out_mime = (
                    (inline.get("mime_type") or inline.get("mimeType") or "image/png")
                    .split(";")[0]
                    .strip()
                    .lower()
                )
                if out_mime not in ("image/png", "image/jpeg", "image/webp"):
                    out_mime = "image/png"
                return raw, out_mime
    raise ProviderError("invalid_provider_response", "Gemini không trả về ảnh kết quả.")


def normalize_ai_png(raw: bytes) -> bytes:
    """Giải mã ảnh AI trả về, kiểm tra giới hạn pixel và xuất PNG sạch EXIF/GPS."""
    try:
        with Image.open(io.BytesIO(raw)) as im:
            if im.width * im.height > MAX_PIXELS or im.width < 1 or im.height < 1:
                raise ValueError("pixel bound")
            out = io.BytesIO()
            ImageOps.exif_transpose(im).convert("RGBA").save(out, format="PNG")
    except Exception as exc:
        raise ProviderError("invalid_generated_image", "Ảnh AI trả về không hợp lệ.") from exc
    data = out.getvalue()
    if len(data) > MAX_OUTPUT_BYTES:
        raise ProviderError("invalid_generated_image", "Ảnh AI vượt quá giới hạn dung lượng.")
    return data


def call_vexon_edit(
    api_key: str,
    base_url: str,
    model: str,
    image: tuple[bytes, str],
    prompt: str,
    *,
    timeout: float = 35.0,
) -> tuple[bytes, str]:
    """Gọi VEXON AI API (OpenAI-compatible /v1/images/edits) để chỉnh sửa ảnh."""
    if not api_key or not base_url.startswith("https://"):
        raise ProviderError("ai_not_configured", "Thiếu VEXON_API_KEY hoặc VEXON_BASE_URL.")
    img_bytes, mime = image
    ext = "jpg" if mime == "image/jpeg" else "png"
    body, ctype = _multipart(
        {"model": model, "prompt": prompt, "response_format": "b64_json"},
        {"image": (f"input.{ext}", img_bytes, mime)},
    )
    req = urllib.request.Request(
        f"{base_url.rstrip('/')}/v1/images/edits",
        data=body,
        method="POST",
        headers={
            "Authorization": f"Bearer {api_key}",
            "Content-Type": ctype,
            "Accept": "application/json",
            "User-Agent": "KHON168-Camera/1.0",
        },
    )
    opener = _no_redirect_opener()
    try:
        with opener.open(req, timeout=timeout) as resp:
            raw = resp.read(MAX_OUTPUT_BYTES * 2)
    except urllib.error.HTTPError as exc:
        if exc.code == 429:
            raise ProviderError("rate_limited", "VEXON AI đang giới hạn tần suất.") from exc
        if exc.code in (400, 422):
            raise ProviderError("generation_blocked", "Yêu cầu bị từ chối bởi VEXON AI.") from exc
        raise ProviderError("provider_unavailable", f"VEXON AI lỗi HTTP {exc.code}.") from exc
    except Exception as exc:
        raise ProviderError("provider_unavailable", "Không thể kết nối VEXON AI.") from exc

    try:
        payload = json.loads(raw.decode("utf-8"))
        b64 = payload["data"][0]["b64_json"]
        out_bytes = base64.b64decode(b64, validate=True)
    except Exception as exc:
        raise ProviderError("provider_unavailable", "Phản hồi từ VEXON AI không hợp lệ.") from exc
    return out_bytes, "image/png"


def edit_image_with_ai(
    image: tuple[bytes, str],
    prompt: str,
    *,
    reference_image: tuple[bytes, str] | None = None,
    config: AIConfig | None = None,
    preferred_provider: str | None = None,
    deadline_seconds: float = 40.0,
) -> tuple[bytes, str]:
    """Chạy chuỗi provider AI theo cấu hình môi trường; trả về ``(png_bytes, provider_name)``."""
    cfg = config or AIConfig.from_env()
    avail = cfg.available_providers()
    if not avail:
        raise ProviderError(
            "ai_not_configured",
            "Chưa cấu hình AI provider (CF_ACCOUNT_ID/CF_API_TOKEN, GEMINI_API_KEY hoặc VEXON_API_KEY).",
        )

    order = avail
    if preferred_provider:
        pref = preferred_provider.strip().lower()
        if pref not in ("cloudflare", "gemini", "vexon"):
            raise ProviderError("invalid_provider", f"Provider AI '{preferred_provider}' không hợp lệ.")
        if pref not in avail:
            raise ProviderError("ai_not_configured", f"Provider AI '{pref}' chưa được cấu hình.")
        order = [pref]
    elif reference_image is not None and "gemini" in avail:
        order = ["gemini"] + [p for p in avail if p != "gemini"]

    deadline = time.monotonic() + deadline_seconds
    attempts: list[tuple[str, callable]] = []
    for prov in order:
        if prov == "cloudflare":
            attempts.append(
                (
                    "cloudflare",
                    lambda: call_cloudflare_edit(
                        cfg.cf_account_id,
                        cfg.cf_api_token,
                        cfg.cf_image_model,
                        image,
                        prompt,
                        image_field=cfg.cf_image_field,
                        timeout=max(3.0, deadline - time.monotonic()),
                    ),
                )
            )
        elif prov == "vexon":
            attempts.append(
                (
                    f"vexon:{cfg.vexon_image_model}",
                    lambda: call_vexon_edit(
                        cfg.vexon_api_key,
                        cfg.vexon_base_url,
                        cfg.vexon_image_model,
                        image,
                        prompt,
                        timeout=max(3.0, deadline - time.monotonic()),
                    ),
                )
            )
        elif prov == "gemini":
            for model in cfg.gemini_image_models:
                attempts.append(
                    (
                        f"gemini:{model}",
                        lambda model=model: call_gemini_edit(
                            cfg.gemini_api_key,
                            model,
                            image,
                            prompt,
                            reference_image=reference_image,
                            timeout=max(3.0, deadline - time.monotonic()),
                        ),
                    )
                )

    last_err: ProviderError | None = None
    errors: list[str] = []
    for prov_label, attempt in attempts:
        if deadline - time.monotonic() < 2.0:
            last_err = last_err or ProviderError("provider_unavailable", "Hết thời gian chờ AI provider.")
            break
        try:
            raw, _ = attempt()
            return normalize_ai_png(raw), prov_label
        except ProviderError as exc:
            last_err = exc
            errors.append(str(exc))
            if exc.code == "generation_blocked":
                break

    if last_err is not None and last_err.code != "generation_blocked" and len(errors) > 1:
        raise ProviderError(last_err.code, " | ".join(errors)[:900])
    raise last_err or ProviderError("provider_unavailable", "Không có provider AI khả dụng.")
