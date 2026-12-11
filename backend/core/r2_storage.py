"""Lưu trữ ảnh kết quả tạm thời trên Cloudflare R2 (chuẩn S3-compatible).

Tên object là chuỗi hex ngẫu nhiên 48 ký tự (capability URL) nằm dưới prefix ``generated/``.
Mỗi object gắn metadata ``expires-at`` để từ chối phục vụ khi hết TTL;
nên bật thêm R2 Lifecycle Rule xóa tự động sau 1 ngày (mức tối thiểu của R2)
để dọn dẹp vật lý các object đã hết hạn.
"""
from __future__ import annotations

import os
import secrets
import time

from core.storage import MIME_EXT, SAFE_NAME, image_type


class R2ImageStore:
    """Bộ lưu trữ ảnh tạm trên Cloudflare R2 thông qua boto3 S3 API."""

    def __init__(self, bucket: str, endpoint: str, *, ttl_seconds: int = 900, now=time.time, client=None):
        if not bucket or not endpoint.startswith("https://"):
            raise ValueError("Cần cấu hình R2_BUCKET và R2_ENDPOINT (HTTPS).")
        if client is None:
            import boto3
            from botocore.config import Config

            access_key = os.getenv("R2_ACCESS_KEY_ID", "").strip()
            secret_key = os.getenv("R2_SECRET_ACCESS_KEY", "").strip()
            client = boto3.client(
                "s3",
                endpoint_url=endpoint,
                region_name="auto",
                aws_access_key_id=access_key or None,
                aws_secret_access_key=secret_key or None,
                config=Config(
                    connect_timeout=3,
                    read_timeout=5,
                    retries={"total_max_attempts": 2},
                    signature_version="s3v4",
                ),
            )
        self.client = client
        self.bucket = bucket
        self.ttl_seconds = ttl_seconds
        self.now = now

    @classmethod
    def from_env(cls, ttl_seconds: int) -> "R2ImageStore":
        """Khởi tạo R2ImageStore từ các biến môi trường."""
        return cls(
            os.environ["R2_BUCKET"].strip(),
            os.environ["R2_ENDPOINT"].strip(),
            ttl_seconds=ttl_seconds,
        )

    def save(self, data: bytes, mime: str) -> str:
        """Tải ảnh kết quả lên bucket R2 kèm metadata thời điểm hết hạn."""
        if mime not in MIME_EXT or image_type(data) != mime:
            raise ValueError("Định dạng ảnh kết quả không được hỗ trợ.")
        name = f"{secrets.token_hex(24)}.{MIME_EXT[mime]}"
        expires_at = str(int(self.now() + self.ttl_seconds))
        self.client.put_object(
            Bucket=self.bucket,
            Key="generated/" + name,
            Body=data,
            ContentType=mime,
            CacheControl="no-store",
            Metadata={"expires-at": expires_at},
        )
        return name

    def read(self, filename: str) -> tuple[bytes, str] | None:
        """Đọc ảnh từ R2; trả về None nếu không tồn tại hoặc đã quá hạn TTL."""
        if not SAFE_NAME.fullmatch(filename):
            return None
        key = "generated/" + filename
        try:
            obj = self.client.get_object(Bucket=self.bucket, Key=key)
        except Exception as exc:
            code = getattr(exc, "response", {}).get("Error", {}).get("Code")
            if code in ("NoSuchKey", "404", "NotFound"):
                return None
            raise

        body = obj["Body"]
        try:
            expires_at = int(obj.get("Metadata", {}).get("expires-at", "0"))
            if expires_at <= self.now():
                # Xóa chủ động nếu object đã hết hạn TTL khi có lượt đọc
                try:
                    self.client.delete_object(Bucket=self.bucket, Key=key)
                except Exception:
                    pass
                return None
            if obj.get("ContentLength", 0) > 10 * 1024 * 1024:
                return None
            data = body.read(10 * 1024 * 1024 + 1)
            mime = image_type(data)
            if len(data) > 10 * 1024 * 1024 or not mime or MIME_EXT[mime] != filename.rsplit(".", 1)[1]:
                return None
            return data, mime
        finally:
            body.close()

    def cleanup(self) -> int:
        """Dọn dẹp chủ động các object hết hạn dưới prefix generated/ (kết hợp R2 Lifecycle)."""
        removed = 0
        now_ts = self.now()
        try:
            paginator = self.client.get_paginator("list_objects_v2")
            for page in paginator.paginate(Bucket=self.bucket, Prefix="generated/"):
                for item in page.get("Contents", []):
                    key = item["Key"]
                    last_modified = item.get("LastModified")
                    if last_modified and (now_ts - last_modified.timestamp()) >= self.ttl_seconds:
                        try:
                            self.client.delete_object(Bucket=self.bucket, Key=key)
                            removed += 1
                        except Exception:
                            pass
        except Exception:
            pass
        return removed

    def close(self) -> None:
        self.client.close()
