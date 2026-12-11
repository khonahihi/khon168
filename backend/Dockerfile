# Hỗ trợ đa kiến trúc bao gồm linux/arm64 (Oracle Cloud VM.Standard.A1.Flex)
FROM python:3.12-slim

# Thiết lập thư mục làm việc, tránh tạo .pyc và giới hạn thread cho OpenCV/NumPy trên 2 OCPU
WORKDIR /app
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    OMP_NUM_THREADS=2 \
    OPENBLAS_NUM_THREADS=2 \
    MKL_NUM_THREADS=2 \
    DATA_DIR=/tmp/khon168-generated \
    TEMPLATE_DIR=/app/images

# Thư viện hệ thống tối thiểu cho OpenCV headless & Pillow trên Debian/Ubuntu ARM64
RUN apt-get update && apt-get install -y --no-install-recommends \
    libglib2.0-0 \
    libgomp1 \
    && rm -rf /var/lib/apt/lists/*

# Cài đặt thư viện Python (dùng prebuilt manylinux_aarch64 wheels)
COPY backend/requirements.txt .
RUN pip install --no-cache-dir --default-timeout=100 -r requirements.txt

# Sao chép mã nguồn backend và thư mục ảnh template KHON168
COPY backend/ .
COPY images/ /app/images/

RUN mkdir -p /tmp/khon168-generated

EXPOSE 8787

# Kiểm tra sức khỏe container định kỳ
HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
  CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8787/health', timeout=3)" || exit 1

# Giữ --workers 1 để SessionManager (captureId) trong RAM đồng bộ giữa các request Photobooth
CMD ["sh", "-c", "uvicorn app:app --host 0.0.0.0 --port ${PORT:-8787} --workers 1 --timeout-keep-alive 30"]
