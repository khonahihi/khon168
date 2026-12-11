# Hướng Dẫn Triển Khai KHON168 trên Oracle Cloud Always Free (ARM64)

Tài liệu này hướng dẫn triển khai **KHON168 Camera & Photobooth Backend** trên máy ảo **Oracle Cloud Always Free (`VM.Standard.A1.Flex`, Ubuntu 24.04 ARM64, 2 OCPU, 12 GB RAM)** kết hợp **Cloudflare Worker API Gateway** và **Cloudflare R2** (tùy chọn).

---

## 1. Kiến trúc tổng thể

```text
[Locket iOS / Shadowrocket Scripts]
  • js/forceGold.js (Remote Config: state=UPDATE, 171 filters)
  • js/khonFilters.js (Client 2 pha $persistentStore, X-Khon-*)
          │  (HTTPS + Bearer / X-Khon-Token)
          ▼
[Cloudflare Worker — API Gateway]  (https://gateway.khonahihi.workers.dev)
  • Xác thực client token, giới hạn payload 64KB
  • Edge Cache (5 phút) cho /v1/camera/config, /v1/camera/catalog, /v1/presets
  • Phục vụ trực tiếp /images/{name} và /pb-result/{name} từ R2 + Edge Cache
  • Ký X-Worker-Secret + X-Khon-Timestamp + X-Khon-Signature (HMAC-SHA256)
          ├──────────────────────────────────────┐
          │ (Cloudflare Tunnel / Render HTTPS)   │ (R2 Binding: IMAGES_BUCKET)
          ▼                                      ▼
[Oracle Cloud ARM64 / Render FastAPI]   [Cloudflare R2 Bucket]
(https://khon-ujrm.onrender.com)        (khon168-photobooth-temp)
  • core/camera_pipeline.py               • Metadata expires-at + Lifecycle Rule
  • core/effects.py & core/filters.py
  • core/composition.py & core/facecrop.py
  • core/ai_providers.py (CF Workers AI / Gemini)
  • ../images/ (Mount read-only 290 ảnh)
```

---

## 2. Tương thích ARM64 & Tối ưu 2 OCPU / 12 GB RAM

- **Kiến trúc `linux/arm64`:** `python:3.12-slim`, `fastapi`, `uvicorn`, `pillow`, `numpy`, `opencv-python-headless`, `boto3` đều có prebuilt wheel `aarch64` trên PyPI.
- **Thư viện hệ thống tối thiểu:** `Dockerfile` cài sẵn `libglib2.0-0` và `libgomp1` cho OpenCV headless trên Debian/Ubuntu ARM64.
- **Giới hạn luồng & tài nguyên:**
  - `OMP_NUM_THREADS=2`, `OPENBLAS_NUM_THREADS=2` tránh quá tải 2 OCPU khi nhiều request chạy song song.
  - Docker Compose giới hạn `cpus: "1.75"`, `memory: 4096M`, `shm_size: "512m"` (chừa RAM cho Ubuntu OS, Docker, `cloudflared`/Nginx và page cache).
  - `uvicorn --workers 1` là **bắt buộc** khi dùng `SessionManager` trong RAM để các shot (`captureId`) của cùng phiên Photobooth không bị phân tán sang worker process khác.
  - `MAX_CONCURRENT=4`, `LOCAL_RATE_LIMIT_PER_MINUTE=120`, `AI_RATE_LIMIT_PER_MINUTE=12`.
  - Log container xoay vòng tự động (`max-size: 10m`, `max-file: 3`) tránh đầy ổ đĩa boot.

---

## 3. Chuẩn bị Oracle Cloud VM (Ubuntu 24.04 ARM64)

### Bước 3.1: Bảo mật SSH
Chạy trên VPS sau khi SSH bằng key mặc định (`ubuntu`):

```bash
# Cập nhật hệ thống
sudo apt update && sudo apt upgrade -y

# Kiểm tra cấu hình SSH: chỉ cho phép đăng nhập bằng SSH Key, tắt PasswordAuthentication
sudo sed -i 's/^#\?PasswordAuthentication.*/PasswordAuthentication no/' /etc/ssh/sshd_config
sudo sed -i 's/^#\?PermitRootLogin.*/PermitRootLogin no/' /etc/ssh/sshd_config
sudo systemctl restart ssh
```

### Bước 3.2: Cấu hình Firewall (Oracle VCN + UFW)
- **Nếu dùng Cloudflare Tunnel (`cloudflared`)** *(khuyên dùng — không cần mở cổng 80/443 công khai)*:
  - Trên Oracle Cloud Console -> **VCN Security List**: chỉ cần giữ cổng **22 (SSH)** (nên giới hạn về IP cá nhân).
  - Trên Ubuntu:
    ```bash
    sudo ufw default deny incoming
    sudo ufw default allow outgoing
    sudo ufw allow OpenSSH
    sudo ufw enable
    ```
- **Nếu dùng Nginx Reverse Proxy trực tiếp (không dùng Tunnel):**
  - Mở cổng **80, 443** trong **Oracle Cloud VCN Security List / NSG** (Source `0.0.0.0/0` hoặc dải IP Cloudflare).
  - Mở trên Ubuntu (`ufw` và `iptables` mặc định của Oracle Ubuntu):
    ```bash
    sudo ufw allow OpenSSH
    sudo ufw allow 80/tcp
    sudo ufw allow 443/tcp
    sudo ufw enable
    # Lưu ý: Image Ubuntu của Oracle Cloud thường có rule iptables chặn sẵn, cần mở thêm:
    sudo iptables -I INPUT 6 -m state --state NEW -p tcp --dport 80 -j ACCEPT
    sudo iptables -I INPUT 6 -m state --state NEW -p tcp --dport 443 -j ACCEPT
    sudo netfilter-persistent save
    ```

### Bước 3.3: Cài đặt Docker & Docker Compose Plugin (Ubuntu 24.04 ARM64)

```bash
sudo apt install -y ca-certificates curl gnupg openssl
sudo install -m 0755 -d /etc/apt/keyrings
curl -fsSL https://download.docker.com/linux/ubuntu/gpg | sudo gpg --dearmor -o /etc/apt/keyrings/docker.gpg
sudo chmod a+r /etc/apt/keyrings/docker.gpg

echo \
  "deb [arch=$(dpkg --print-architecture) signed-by=/etc/apt/keyrings/docker.gpg] https://download.docker.com/linux/ubuntu \
  $(. /etc/os-release && echo "$VERSION_CODENAME") stable" | \
  sudo tee /etc/apt/sources.list.d/docker.list > /dev/null

sudo apt update
sudo apt install -y docker-ce docker-ce-cli containerd.io docker-buildx-plugin docker-compose-plugin
sudo usermod -aG docker $USER
# Đăng xuất và đăng nhập lại SSH để nhận nhóm docker, sau đó kiểm tra:
docker --version && docker compose version
```

---

## 4. Chạy Backend trên VPS & Health Check

```bash
git clone https://github.com/khonahihi/khon168.git
cd khon168/backend
cp .env.example .env

# Tạo khóa bí mật ngẫu nhiên (lưu lại để nạp cho Cloudflare Worker)
openssl rand -hex 32   # Dùng cho WORKER_SHARED_SECRET
openssl rand -hex 32   # Dùng cho VPS_HMAC_SECRET
openssl rand -hex 24   # Dùng cho APP_ACCESS_TOKEN
```

Điền các giá trị vào `backend/.env` (tùy chọn thêm `CF_ACCOUNT_ID` + `CF_API_TOKEN` hoặc `GEMINI_API_KEY` nếu bật AI Camera), sau đó khởi chạy:

```bash
docker compose up -d --build
```

**Kiểm tra trạng thái & Health check:**

```bash
docker compose ps
docker inspect --format='{{.State.Health.Status}}' khon168-photobooth-backend
curl -s http://127.0.0.1:8787/health
```

Kết quả mẫu mong đợi: `"ok": true`, `"service": "khon168-camera-backend"`, `"templateCount": 290`.

---

## 5. Kết nối Cloudflare Tunnel & Triển khai Worker Gateway

### 5.1. Cài `cloudflared` (ARM64) trỏ vào `http://127.0.0.1:8787`
Trên Cloudflare Zero Trust Dashboard tạo Tunnel (ví dụ `vps-photobooth.domain-cua-ban.com` -> `http://127.0.0.1:8787`), rồi cài service trên Ubuntu ARM64:

```bash
curl -fsSL https://github.com/cloudflare/cloudflared/releases/latest/download/cloudflared-linux-arm64.deb -o cloudflared.deb
sudo dpkg -i cloudflared.deb
sudo cloudflared service install <TUNNEL_TOKEN>
```

### 5.2. Triển khai Cloudflare Worker (`worker/`)
Chạy trên máy cá nhân hoặc CI (không lưu secret trong git):

```bash
cd worker
npm install
# Cấu hình tập trung trong config/endpoints.json và worker/wrangler.toml:
#   VPS_ORIGIN = "https://khon-ujrm.onrender.com"
#   GATEWAY_ORIGIN = "https://gateway.khonahihi.workers.dev"
npx wrangler secret put APP_ACCESS_TOKEN
npx wrangler secret put WORKER_SHARED_SECRET
npx wrangler secret put VPS_HMAC_SECRET
npx wrangler deploy
```

Kiểm tra Gateway:

```bash
curl -s https://gateway.khonahihi.workers.dev/health
```

---

## 6. Đánh giá Storage tạm (Local Disk vs Cloudflare R2)

| Tiêu chí | `IMAGE_STORE=file` (Mặc định) | `IMAGE_STORE=r2` (Cloudflare R2) |
|---|---|---|
| **Hiệu năng** | Rất nhanh trên ổ đĩa Docker volume, 0 độ trễ mạng. | Tốt qua S3 API; Worker đọc trực tiếp từ R2 binding cực nhanh ở edge. |
| **TTL & Tự động dọn rác** | `FileImageStore` tự xóa sau `IMAGE_TTL_SECONDS` (900s) qua vòng lặp nền 60s và khi đọc quá hạn. | `R2ImageStore` kiểm tra metadata `expires-at` khi đọc + vòng lặp 60s + **R2 Lifecycle Rule** (Prefix `generated/`, Delete after 1 day). |
| **Phù hợp** | 1 VPS Oracle Cloud Always Free (khuyên dùng giai đoạn đầu). | Khi mở rộng nhiều VPS hoặc muốn giảm tải băng thông đọc `/images/` khỏi VPS. |

---

## 7. Vận hành: Restart, Backup & Cập nhật

- **Xem log & Restart:**
  ```bash
  cd ~/khon168/backend
  docker compose logs -f --tail=100
  docker compose restart
  ```
- **Backup cấu hình & dữ liệu quan trọng:**
  - `backend/.env` (chứa secret, lưu bản sao mã hóa ngoài VPS).
  - `images/` (đã được quản lý trên GitHub).
  - Thư mục `/tmp/khon168-generated` chỉ chứa ảnh tạm TTL 15 phút nên **không cần backup**.
- **Cập nhật phiên bản mới:**
  ```bash
  cd ~/khon168
  git pull origin main
  cd backend
  docker compose up -d --build
  docker image prune -f
  ```
