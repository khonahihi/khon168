"""Quản lý phiên chụp Photobooth nhiều tấm (multi-shot session) tạm thời trong RAM.

Hỗ trợ luồng chụp từng tấm (1..4 ảnh) cho cùng một ``presetId``:
- Tạo phiên mới với ``presetId`` và số ô (``slotCount``) tương ứng.
- Ghi nhận từng URL ảnh chụp vào phiên theo thứ tự hoặc vị trí slot.
- Tự động hết hạn và dọn dẹp các phiên quá thời gian TTL.
"""
from __future__ import annotations

import secrets
import threading
import time
from dataclasses import dataclass, field


@dataclass
class PhotoboothSession:
    """Thông tin một phiên chụp Photobooth nhiều tấm."""

    session_id: str
    preset_id: str
    slot_count: int
    created_at: float
    expires_at: float
    shots: list[str] = field(default_factory=list)
    status: str = "collecting"  # collecting | ready | completed
    output_filename: str | None = None


class SessionManager:
    """Bộ quản lý phiên Photobooth an toàn luồng (thread-safe) có TTL."""

    def __init__(self, ttl_seconds: int = 900, max_sessions: int = 2000, now=time.time):
        self.ttl_seconds = ttl_seconds
        self.max_sessions = max_sessions
        self.now = now
        self._lock = threading.Lock()
        self._sessions: dict[str, PhotoboothSession] = {}

    def create(self, preset_id: str, slot_count: int) -> PhotoboothSession:
        """Tạo một phiên chụp Photobooth mới."""
        now_ts = self.now()
        with self._lock:
            self._cleanup_locked(now_ts)
            if len(self._sessions) >= self.max_sessions:
                # Xóa phiên cũ nhất nếu đạt giới hạn bộ nhớ
                oldest_id = min(self._sessions, key=lambda k: self._sessions[k].created_at)
                self._sessions.pop(oldest_id, None)

            sid = secrets.token_urlsafe(18)
            session = PhotoboothSession(
                session_id=sid,
                preset_id=preset_id,
                slot_count=slot_count,
                created_at=now_ts,
                expires_at=now_ts + self.ttl_seconds,
            )
            self._sessions[sid] = session
            return session

    def get(self, session_id: str) -> PhotoboothSession | None:
        """Lấy thông tin phiên nếu còn tồn tại và chưa hết hạn."""
        now_ts = self.now()
        with self._lock:
            self._cleanup_locked(now_ts)
            return self._sessions.get(session_id)

    def add_shot(self, session_id: str, image_url: str) -> PhotoboothSession | None:
        """Thêm một URL ảnh vừa chụp vào phiên."""
        now_ts = self.now()
        with self._lock:
            self._cleanup_locked(now_ts)
            session = self._sessions.get(session_id)
            if session is None:
                return None
            if len(session.shots) >= session.slot_count:
                raise ValueError("Phiên đã đủ số lượng ảnh theo khung.")
            session.shots.append(image_url)
            if len(session.shots) >= session.slot_count:
                session.status = "ready"
            return session

    def mark_completed(self, session_id: str, output_filename: str) -> None:
        """Đánh dấu phiên đã ghép ảnh xong và lưu tên file kết quả."""
        with self._lock:
            session = self._sessions.get(session_id)
            if session is not None:
                session.status = "completed"
                session.output_filename = output_filename

    def cleanup(self) -> int:
        """Dọn dẹp các phiên đã hết hạn TTL."""
        with self._lock:
            return self._cleanup_locked(self.now())

    def _cleanup_locked(self, now_ts: float) -> int:
        expired = [sid for sid, s in self._sessions.items() if s.expires_at <= now_ts]
        for sid in expired:
            self._sessions.pop(sid, None)
        return len(expired)
