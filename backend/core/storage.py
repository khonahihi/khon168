"""Lưu trữ ảnh kết quả tạm thời trên ổ đĩa VPS với TTL và tự động dọn dẹp.

Mỗi ảnh sinh ra được đặt tên ngẫu nhiên 48 ký tự hex (capability URL),
hết hạn sau ``ttl_seconds`` và tự động bị xóa khi hết hạn.
"""
from __future__ import annotations

import os
import re
import secrets
import stat
import threading
import time
from pathlib import Path

MIME_EXT = {"image/png": "png", "image/jpeg": "jpg", "image/webp": "webp"}
SAFE_NAME = re.compile(r"[a-f0-9]{48}\.(?:png|jpg|webp)\Z")


def image_type(data: bytes) -> str | None:
    """Nhận diện định dạng ảnh qua magic bytes (chưa giải mã pixel)."""
    if not isinstance(data, bytes):
        return None
    if (
        len(data) >= 24
        and data[:8] == b"\x89PNG\r\n\x1a\n"
        and data[12:16] == b"IHDR"
        and int.from_bytes(data[16:20], "big") > 0
        and int.from_bytes(data[20:24], "big") > 0
    ):
        return "image/png"
    if len(data) > 4 and data[:3] == b"\xff\xd8\xff" and data[-2:] == b"\xff\xd9":
        return "image/jpeg"
    if (
        len(data) >= 16
        and data[:4] == b"RIFF"
        and data[8:12] == b"WEBP"
        and int.from_bytes(data[4:8], "little") + 8 == len(data)
    ):
        return "image/webp"
    return None


class FileImageStore:
    """Bộ lưu trữ ảnh tạm trên thư mục cục bộ của VPS."""

    def __init__(self, directory: str | Path, ttl_seconds: int = 900, now=time.time):
        self.directory = Path(directory).resolve()
        self.ttl_seconds = ttl_seconds
        self.now = now
        self._lock = threading.Lock()

    def save(self, data: bytes, mime: str) -> str:
        """Lưu ảnh mới và trả về tên file ngẫu nhiên."""
        if mime not in MIME_EXT or image_type(data) != mime:
            raise ValueError("Định dạng ảnh kết quả không được hỗ trợ.")
        self.directory.mkdir(parents=True, exist_ok=True)
        for _ in range(3):
            name = f"{secrets.token_hex(24)}.{MIME_EXT[mime]}"
            try:
                with (self.directory / name).open("xb") as handle:
                    try:
                        os.chmod(handle.name, 0o600)
                    except OSError:
                        pass  # Trên Windows dùng ACL mặc định
                    handle.write(data)
                stamp = self.now()
                os.utime(self.directory / name, (stamp, stamp))
                return name
            except FileExistsError:
                continue
        raise OSError("Không thể cấp phát tên file cho ảnh kết quả.")

    def read(self, filename: str) -> tuple[bytes, str] | None:
        """Đọc ảnh nếu còn tồn tại và chưa hết hạn TTL; tự xóa nếu đã quá hạn."""
        if not SAFE_NAME.fullmatch(filename):
            return None
        path = self.directory / filename
        with self._lock:
            try:
                info = path.lstat()
                if not stat.S_ISREG(info.st_mode) or path.is_symlink():
                    return None
                if self.now() - info.st_mtime >= self.ttl_seconds:
                    path.unlink(missing_ok=True)
                    return None
                mime = next(m for m, ext in MIME_EXT.items() if filename.endswith("." + ext))
                return path.read_bytes(), mime
            except FileNotFoundError:
                return None

    def cleanup(self) -> int:
        """Quét và xóa các file ảnh đã hết hạn TTL, trả về số file đã xóa."""
        removed = 0
        with self._lock:
            try:
                paths = list(self.directory.iterdir())
            except FileNotFoundError:
                return 0
            for path in paths:
                if not SAFE_NAME.fullmatch(path.name):
                    continue
                try:
                    info = path.lstat()
                    if stat.S_ISREG(info.st_mode) and self.now() - info.st_mtime >= self.ttl_seconds:
                        path.unlink(missing_ok=True)
                        removed += 1
                except FileNotFoundError:
                    pass
        return removed

    def close(self) -> None:
        pass
