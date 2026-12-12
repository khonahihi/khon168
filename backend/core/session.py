"""Quản lý phiên chụp Photobooth nhiều tấm (captureId / shotIndex / requestId) có TTL.

Hỗ trợ đầy đủ vòng đời chụp nhiều ảnh của Chunn & KHON168:
- Quản lý theo ``captureId`` (khóa phiên chụp) và ``shotIndex`` (1..total_shots).
- Chống trùng lặp & hỗ trợ retry an toàn qua ``requestId`` (idempotency) hoặc cặp ``(shotIndex, imageUrl)``.
- Kiểm soát thứ tự ``shotIndex`` chặt chẽ (từ chối sai thứ tự hoặc xung đột ảnh).
- Hỗ trợ nhiều phiên đồng thời an toàn luồng (thread-safe) với khóa riêng cho từng capture.
- Tự động hết hạn và dọn dẹp các phiên quá TTL.
"""
from __future__ import annotations

import secrets
import threading
import time
from dataclasses import dataclass, field


class CaptureError(Exception):
    """Lỗi trạng thái hoặc thứ tự trong phiên chụp Photobooth."""

    def __init__(self, status: int, code: str, message: str):
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message


@dataclass
class ShotRecord:
    """Kết quả đã ghi nhận cho một requestId / shotIndex để phục vụ idempotency."""

    request_id: str
    capture_id: str
    shot_index: int
    total_shots: int
    complete: bool
    image_url: str
    output_filename: str | None = None
    output_url: str | None = None
    source_image_count: int = 1


@dataclass
class PhotoboothSession:
    """Trạng thái một phiên chụp Photobooth (captureId)."""

    session_id: str
    preset_id: str
    slot_count: int
    created_at: float
    expires_at: float
    next_shot: int = 1
    complete: bool = False
    status: str = "collecting"  # collecting | ready | completed
    shots: dict[int, str] = field(default_factory=dict)
    requests: dict[str, ShotRecord] = field(default_factory=dict)
    shot_records: dict[int, ShotRecord] = field(default_factory=dict)
    output_filename: str | None = None
    lock: threading.Lock = field(default_factory=threading.Lock, repr=False)

    @property
    def ordered_shots(self) -> list[str]:
        """Trả về danh sách URL ảnh theo đúng thứ tự shotIndex 1..slot_count."""
        return [self.shots[i] for i in range(1, self.slot_count + 1) if i in self.shots]


class SessionManager:
    """Bộ quản lý phiên chụp Photobooth an toàn luồng và hỗ trợ idempotency."""

    def __init__(self, ttl_seconds: int = 900, max_sessions: int = 2000, now=time.time):
        self.ttl_seconds = ttl_seconds
        self.max_sessions = max_sessions
        self.now = now
        self._lock = threading.Lock()
        self._sessions: dict[str, PhotoboothSession] = {}

    def create(self, preset_id: str, slot_count: int, capture_id: str | None = None) -> PhotoboothSession:
        """Tạo một phiên chụp Photobooth mới (dùng capture_id nếu có hoặc sinh ngẫu nhiên)."""
        now_ts = self.now()
        sid = capture_id or secrets.token_urlsafe(18)
        with self._lock:
            self._cleanup_locked(now_ts)
            if sid in self._sessions:
                return self._sessions[sid]
            if len(self._sessions) >= self.max_sessions:
                oldest_id = min(self._sessions, key=lambda k: self._sessions[k].created_at)
                self._sessions.pop(oldest_id, None)

            session = PhotoboothSession(
                session_id=sid,
                preset_id=preset_id,
                slot_count=slot_count,
                created_at=now_ts,
                expires_at=now_ts + self.ttl_seconds,
            )
            self._sessions[sid] = session
            return session

    def get_or_create(self, capture_id: str, preset_id: str, slot_count: int) -> PhotoboothSession:
        """Lấy phiên hiện có theo capture_id hoặc tạo mới nếu chưa tồn tại / đã hết hạn."""
        now_ts = self.now()
        with self._lock:
            self._cleanup_locked(now_ts)
            existing = self._sessions.get(capture_id)
            if existing is not None:
                return existing
            if len(self._sessions) >= self.max_sessions:
                oldest_id = min(self._sessions, key=lambda k: self._sessions[k].created_at)
                self._sessions.pop(oldest_id, None)
            session = PhotoboothSession(
                session_id=capture_id,
                preset_id=preset_id,
                slot_count=slot_count,
                created_at=now_ts,
                expires_at=now_ts + self.ttl_seconds,
            )
            self._sessions[capture_id] = session
            return session

    def get(self, session_id: str) -> PhotoboothSession | None:
        """Lấy thông tin phiên nếu còn tồn tại và chưa hết hạn."""
        now_ts = self.now()
        with self._lock:
            self._cleanup_locked(now_ts)
            return self._sessions.get(session_id)

    def prepare_capture_shot(
        self,
        session: PhotoboothSession,
        *,
        request_id: str,
        preset_id: str,
        shot_index: int,
        image_url: str,
    ) -> tuple[ShotRecord | None, bool]:
        """Kiểm tra trạng thái capture trước khi xử lý (gọi bên trong session.lock).

        Trả về ``(cached_record, should_compose)``:
        - Nếu ``cached_record`` khác None -> request trùng hoặc retry an toàn, trả về ngay.
        - Nếu ``cached_record`` là None -> hợp lệ để ghi nhận shot; ``should_compose`` cho biết
          đây có phải tấm cuối cùng cần chạy composition hay không.
        """
        if session.preset_id != preset_id:
            raise CaptureError(
                409,
                "preset_mismatch",
                f"captureId '{session.session_id}' đang gắn với preset '{session.preset_id}', không khớp '{preset_id}'.",
            )

        # 1. Trùng requestId -> trả kết quả idempotent
        if request_id and request_id in session.requests:
            return session.requests[request_id], False

        # 2. Kiểm tra phạm vi shotIndex
        if shot_index < 1 or shot_index > session.slot_count:
            if session.complete:
                raise CaptureError(409, "capture_already_complete", "Phiên chụp đã hoàn tất.")
            raise CaptureError(
                400,
                "invalid_shot_index",
                f"shotIndex={shot_index} nằm ngoài phạm vi 1..{session.slot_count}.",
            )

        # 3. Nếu shotIndex đã được ghi nhận trước đó -> kiểm tra retry cùng ảnh hay xung đột ảnh khác
        if shot_index in session.shot_records:
            prev = session.shot_records[shot_index]
            if prev.image_url == image_url:
                if request_id:
                    session.requests[request_id] = prev
                return prev, False
            raise CaptureError(
                409,
                "shot_conflict",
                f"shotIndex={shot_index} đã được chụp với một ảnh khác.",
            )

        # 4. Nếu phiên đã hoàn tất nhưng nhận shotIndex mới -> từ chối
        if session.complete:
            raise CaptureError(409, "capture_already_complete", "Phiên chụp đã hoàn tất.")

        # 5. Kiểm tra đúng thứ tự shotIndex
        if shot_index != session.next_shot:
            raise CaptureError(
                409,
                "invalid_shot_order",
                f"Đang chờ shotIndex={session.next_shot}, nhưng nhận được shotIndex={shot_index}.",
            )

        session.expires_at = self.now() + self.ttl_seconds
        should_compose = shot_index == session.slot_count
        return None, should_compose

    def commit_capture_shot(
        self,
        session: PhotoboothSession,
        *,
        request_id: str,
        shot_index: int,
        image_url: str,
        output_filename: str | None = None,
        output_url: str | None = None,
    ) -> ShotRecord:
        """Ghi nhận kết quả shot vào phiên sau khi xử lý thành công."""
        complete = shot_index == session.slot_count
        session.shots[shot_index] = image_url
        session.next_shot = shot_index + 1
        session.expires_at = self.now() + self.ttl_seconds

        if complete:
            session.complete = True
            session.status = "completed"
            session.output_filename = output_filename
        elif len(session.shots) >= session.slot_count:
            session.status = "ready"

        record = ShotRecord(
            request_id=request_id,
            capture_id=session.session_id,
            shot_index=shot_index,
            total_shots=session.slot_count,
            complete=complete,
            image_url=image_url,
            output_filename=output_filename,
            output_url=output_url or image_url,
            source_image_count=len(session.shots),
        )
        session.shot_records[shot_index] = record
        if request_id:
            session.requests[request_id] = record
        return record

    def add_shot(self, session_id: str, image_url: str) -> PhotoboothSession | None:
        """Thêm ảnh theo kiểu tuần tự cho API ``/v1/sessions/{id}/shots``."""
        now_ts = self.now()
        with self._lock:
            self._cleanup_locked(now_ts)
            session = self._sessions.get(session_id)
            if session is None:
                return None

        with session.lock:
            if session.complete or len(session.shots) >= session.slot_count:
                raise ValueError("Phiên đã đủ số lượng ảnh theo khung.")
            idx = session.next_shot
            session.shots[idx] = image_url
            session.next_shot = idx + 1
            session.expires_at = self.now() + self.ttl_seconds
            if len(session.shots) >= session.slot_count:
                session.status = "ready"
            return session

    def mark_completed(self, session_id: str, output_filename: str) -> None:
        """Đánh dấu phiên đã ghép ảnh xong và lưu tên file kết quả."""
        session = self.get(session_id)
        if session is not None:
            with session.lock:
                session.complete = True
                session.status = "completed"
                session.output_filename = output_filename

    def delete(self, session_id: str) -> None:
        """Xóa phiên chụp khỏi bộ nhớ (dùng khi bắt đầu lượt Photobooth mới)."""
        with self._lock:
            self._sessions.pop(session_id, None)

    def cleanup(self) -> int:
        """Dọn dẹp các phiên đã hết hạn TTL."""
        with self._lock:
            return self._cleanup_locked(self.now())

    def _cleanup_locked(self, now_ts: float) -> int:
        expired = [sid for sid, s in self._sessions.items() if s.expires_at <= now_ts]
        for sid in expired:
            self._sessions.pop(sid, None)
        return len(expired)
