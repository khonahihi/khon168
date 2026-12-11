"""Module tải ảnh đầu vào an toàn (chống SSRF) cho KHON168 Photobooth Backend.

Chỉ cho phép giao thức HTTPS, kiểm tra danh sách domain hợp lệ (allowlist),
chỉ kết nối tới địa chỉ IP công cộng (chặn private/loopback/link-local),
không đi theo redirect và giới hạn dung lượng cũng như thời gian tải.
"""
from __future__ import annotations

import http.client
import ipaddress
import socket
import ssl
import time
from dataclasses import dataclass
from urllib.parse import urlsplit

# Danh sách domain ảnh đầu vào mặc định (Firebase / Locket / GitHub Raw)
DEFAULT_HOSTS = (
    "firebasestorage.googleapis.com",
    "storage.googleapis.com",
    "cdn.locketcamera.com",
    "raw.githubusercontent.com",
    # Tiền tố dấu chấm cho phép mọi subdomain hợp lệ
    ".storage.googleapis.com",
    ".firebasestorage.app",
    ".appspot.com",
    ".googleusercontent.com",
    ".locketcamera.com",
)

MIB = 1024 * 1024


def host_allowed(host: str, allowed_hosts) -> bool:
    """Kiểm tra hostname có nằm trong danh sách cho phép hay không."""
    for entry in allowed_hosts:
        if entry.startswith("."):
            if host.endswith(entry) and len(host) > len(entry):
                return True
        elif host == entry:
            return True
    return False


class DownloadError(Exception):
    """Lỗi xảy ra khi kiểm tra URL hoặc tải ảnh từ nguồn ngoài."""

    def __init__(self, code: str, message: str = ""):
        super().__init__(message or code)
        self.code = code


def is_public_address(address: str) -> bool:
    """Xác minh địa chỉ IP là IP công cộng hợp lệ (chống SSRF nội bộ)."""
    try:
        ip = ipaddress.ip_address(address)
    except ValueError:
        return False
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    return ip.is_global and not ip.is_multicast and not ip.is_reserved and not ip.is_unspecified


@dataclass(frozen=True)
class ValidatedUrl:
    """Thông tin URL đã được kiểm tra và phân giải DNS sang các IP an toàn."""

    url: str
    host: str
    path: str
    query: str
    addresses: tuple[str, ...]


def validate_input_url(value: str, allowed_hosts, timeout: float = 3) -> ValidatedUrl:
    """Kiểm tra tính hợp lệ của URL ảnh và phân giải DNS trước khi tải."""
    if not isinstance(value, str) or not value or len(value) > 4096 or "#" in value:
        raise DownloadError("unsafe_image_url", "URL ảnh không hợp lệ.")
    try:
        parts = urlsplit(value)
        host = (parts.hostname or "").lower()
        port = parts.port
    except ValueError:
        raise DownloadError("unsafe_image_url", "URL ảnh không hợp lệ.")

    if parts.scheme != "https" or not host or "@" in parts.netloc or port not in (None, 443):
        raise DownloadError("unsafe_image_url", "URL ảnh phải sử dụng HTTPS với domain hợp lệ.")
    if not host_allowed(host, allowed_hosts):
        raise DownloadError("unsafe_image_url", "Domain của URL ảnh không nằm trong danh sách cho phép.")

    try:
        infos = socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM)
        addresses = tuple(dict.fromkeys(i[4][0] for i in infos))
    except OSError:
        raise DownloadError("image_dns_failed", "Không thể phân giải DNS cho domain ảnh.")

    if not addresses:
        raise DownloadError("image_dns_failed", "Không tìm thấy địa chỉ IP cho domain ảnh.")
    if any(not is_public_address(a) for a in addresses):
        raise DownloadError("unsafe_image_host", "Domain ảnh phải trỏ tới địa chỉ IP công cộng.")

    return ValidatedUrl(value, host, parts.path or "/", parts.query, addresses)


def download_image(url: ValidatedUrl, *, max_bytes: int = 10 * MIB, timeout: float = 8) -> tuple[bytes, str]:
    """Tải ảnh qua kết nối HTTPS gắn thẳng IP đã kiểm tra, không redirect, có giới hạn."""
    deadline = time.monotonic() + timeout
    ctx = ssl.create_default_context()
    last_err = None

    for address in url.addresses:
        try:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise DownloadError("image_download_failed", "Hết thời gian chờ tải ảnh.")

            raw = socket.create_connection((address, 443), timeout=remaining)
            try:
                sock = ctx.wrap_socket(raw, server_hostname=url.host)
            except Exception:
                raw.close()
                raise

            conn = http.client.HTTPSConnection(url.host, timeout=remaining)
            conn.sock = sock
            target = url.path + (("?" + url.query) if url.query else "")
            conn.request(
                "GET",
                target,
                headers={
                    "Host": url.host,
                    "Accept": "image/png,image/jpeg,image/webp",
                    "User-Agent": "KHON168-Photobooth/1.0",
                    "Connection": "close",
                },
            )
            sock.settimeout(max(0.001, deadline - time.monotonic()))
            resp = conn.getresponse()

            if 300 <= resp.status < 400:
                conn.close()
                raise DownloadError("image_download_failed", "Không cho phép chuyển hướng (redirect).")
            if not 200 <= resp.status < 300:
                conn.close()
                raise DownloadError("image_download_failed", "Không thể tải ảnh từ nguồn.")

            ctype = resp.getheader("Content-Type", "").split(";", 1)[0].strip().lower()
            clen = resp.getheader("Content-Length")
            if clen is not None and (not clen.isdigit() or int(clen) > max_bytes):
                conn.close()
                raise DownloadError("image_download_failed", "Dung lượng ảnh vượt quá giới hạn.")

            chunks, size = [], 0
            while True:
                if time.monotonic() > deadline:
                    conn.close()
                    raise DownloadError("image_download_failed", "Quá thời gian tải ảnh.")
                chunk = resp.read1(min(64 * 1024, max_bytes + 1 - size))
                if not chunk:
                    break
                chunks.append(chunk)
                size += len(chunk)
                if size > max_bytes:
                    conn.close()
                    raise DownloadError("image_download_failed", "Dung lượng ảnh vượt quá giới hạn.")
            conn.close()

            data = b"".join(chunks)
            if ctype not in ("image/png", "image/jpeg", "image/webp"):
                raise DownloadError("unsupported_image", "Chỉ hỗ trợ ảnh PNG, JPEG hoặc WebP.")
            return data, ctype
        except DownloadError:
            raise
        except Exception as exc:
            last_err = exc
            continue

    raise DownloadError("image_download_failed", str(last_err) if last_err else "Tải ảnh thất bại.")
