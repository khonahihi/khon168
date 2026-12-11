FROM python:3.12-slim

# Thiết lập thư mục làm việc và không tạo file .pyc
WORKDIR /app
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    DATA_DIR=/tmp/khon168-generated \
    TEMPLATE_DIR=/app/images

# Cài đặt các thư viện Python cần thiết
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# Sao chép mã nguồn backend (các file template ../images sẽ được mount qua Docker Compose)
COPY . .

RUN mkdir -p /tmp/khon168-generated

EXPOSE 8787

# Kiểm tra sức khỏe container định kỳ
HEALTHCHECK --interval=30s --timeout=5s --start-period=15s --retries=3 \
  CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8787/health', timeout=3)" || exit 1

CMD ["sh", "-c", "uvicorn app:app --host 0.0.0.0 --port ${PORT:-8787} --workers 1"]
