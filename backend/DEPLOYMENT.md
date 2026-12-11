# Hướng Dẫn Triển Khai KHON168 Photobooth Backend & Cloudflare Worker Gateway

## 1. Kiến trúc tổng thể

```text
[Locket iOS / Shadowrocket]
          │  (HTTPS + Bearer APP_ACCESS_TOKEN)
          ▼
[Cloudflare Worker — API Gateway]  (worker/src/index.js)
          │  • Xác thực client token, giới hạn kích thước payload
          │  • Ký X-Worker-Secret + X-Khon-Timestamp + X-Khon-Signature (HMAC-SHA256)
          │  • Viết lại outputUrl về domain Gateway
          ├──────────────────────────────────────┐
          │ (Proxy API xử lý ảnh)               │ (Tùy chọn: đọc trực tiếp /images/{name})
          ▼                                      ▼
[VPS Docker — FastAPI Backend]          [Cloudflare R2 Bucket]
(backend/app.py)                        (khon168-photobooth-temp)
  • core/composition.py (Pillow + OpenCV) • Lưu ảnh tạm dưới generated/
  • core/facecrop.py (YuNet ONNX)         • Metadata expires-at + Lifecycle Rule
  • core/filters.py (Camera Filters cục bộ)
  • core/session.py (Phiên chụp nhiều tấm)
  • core/net.py (Chống SSRF, chỉ HTTPS IP công cộng)
  • ../images/ (Mount read-only 290 template KHON168)
```

> [!NOTE]
> Phiên bản này tập trung vào **Photobooth**, **Frame/Overlay**, **Session nhiều tấm** và **Camera Filters cục bộ**. Tính năng **AI Filter** chưa được triển khai (trả về mã lỗi `501 ai_filter_not_implemented` nếu có yêu cầu `ai_*`).

---

## 2. Các thành phần kế thừa từ `nguyenngan1405/Locket-Gold`

| Thành phần nguồn | Vị trí mới trong KHON168 | Điều chỉnh cho KHON168 |
|---|---|---|
| `backend/composition.py` | `backend/core/composition.py` | Giữ nguyên logic tách cửa sổ alpha (`_window_masks`) & xuất PNG sạch metadata; bổ sung cơ chế tự động nhận diện trực tiếp 230+ template `pb_khung1..4_*`, `cmt_*` từ thư mục `images/` và chia lưới dự phòng khi overlay trong suốt toàn khung. |
| `backend/facecrop.py` + YuNet ONNX | `backend/core/facecrop.py` + `backend/models/` | Giữ nguyên thuật toán phát hiện khuôn mặt trong RAM để căn tâm cắt ảnh không bị mất đầu/cằm. |
| `backend/filters.py` | `backend/core/filters.py` | Chuyển đổi sang ánh xạ đầy đủ 19 bộ lọc `photo_effect_*` của `forceGold.js` cùng các bộ lọc cục bộ cơ bản (OpenCV/NumPy). |
| `backend/net.py` | `backend/core/net.py` | Giữ nguyên cơ chế chống SSRF (allowlist host, chỉ HTTPS port 443, kiểm tra IP công cộng, chặn redirect); bổ sung `raw.githubusercontent.com` vào `DEFAULT_HOSTS`. |
| `backend/storage.py` & `r2_storage.py` | `backend/core/storage.py` & `core/r2_storage.py` | Giữ nguyên capability URL 48-hex, kiểm tra magic bytes, bổ sung đếm số file đã dọn trong `cleanup()`. |
| `app.py` | `backend/app.py` + `backend/core/session.py` | Bổ sung xác thực Worker-to-VPS (HMAC-SHA256), quản lý phiên nhiều tấm `/v1/sessions`, endpoint tương thích `/generateFilteredImage`, `/v1/images/filter`, `/v1/presets`. |

---

## 3. Đánh giá Storage cho ảnh tạm (TTL & Tự động dọn dữ liệu)

| Tiêu chí | `FileImageStore` (Ổ đĩa VPS) | `R2ImageStore` (Cloudflare R2) |
|---|---|---|
| **Tốc độ ghi/đọc** | Rất nhanh (I/O cục bộ trên SSD VPS). | Nhanh (qua S3 API HTTPS); đọc qua Worker R2 binding cực nhanh ở edge. |
| **Chi phí** | 0đ phát sinh ngoài tiền thuê VPS. | Miễn phí egress (0đ băng thông ra); 10GB lưu trữ miễn phí/tháng. |
| **Cơ chế TTL & Dọn rác** | Tự động xóa sau `IMAGE_TTL_SECONDS` (mặc định 900s = 15 phút) qua vòng lặp nền 60s và khi có lượt đọc quá hạn. | Kiểm tra metadata `expires-at` khi đọc (xóa ngay nếu quá hạn) + vòng lặp `cleanup()` 60s + **R2 Lifecycle Rule** xóa vật lý sau 1 ngày (mức tối thiểu của R2). |
| **Khả năng mở rộng** | Chỉ phù hợp 1 VPS duy nhất. | Hỗ trợ nhiều VPS xử lý song song và Worker đọc trực tiếp từ R2 không cần qua VPS. |

**Khuyến nghị:**
- **Giai đoạn 1 (1 VPS):** Dùng `IMAGE_STORE=file` để đơn giản hóa vận hành, độ trễ thấp nhất và tự xóa sạch sau 15 phút.
- **Giai đoạn mở rộng (nhiều VPS hoặc giảm tải băng thông VPS):** Chuyển sang `IMAGE_STORE=r2`, gắn binding `IMAGES_BUCKET` trên Cloudflare Worker để Worker phục vụ `/images/{name}` trực tiếp từ R2, đồng thời bật **Lifecycle Rule** trên R2 Dashboard (Prefix: `generated/`, Action: Delete object after 1 day).

---

## 4. Bảo mật Worker-to-VPS

1. **Ẩn IP VPS:** Chỉ mở cổng `127.0.0.1:8787` trên VPS (qua `docker-compose.yml`), kết nối ra ngoài thông qua **Cloudflare Tunnel (`cloudflared`)** hoặc **Nginx Reverse Proxy + Cloudflare Origin CA / Authenticated Origin Pulls**.
2. **Xác thực hai lớp trên từng request:**
   - `X-Worker-Secret`: Khóa bí mật dùng chung giữa Worker và VPS.
   - `X-Khon-Timestamp` + `X-Khon-Signature`: Chữ ký `HMAC-SHA256(VPS_HMAC_SECRET, "<ts>.<METHOD>.<PATH>.<sha256_body>")`. VPS từ chối mọi request lệch quá ±300 giây (chống replay attack) hoặc sai chữ ký.

---

## 5. Các bước triển khai

### Bước 1: Triển khai Backend trên VPS (Docker Compose)

```bash
cd backend
cp .env.example .env
# Tạo chuỗi bí mật ngẫu nhiên cho WORKER_SHARED_SECRET và VPS_HMAC_SECRET:
openssl rand -hex 32
openssl rand -hex 32
# Điền vào file .env rồi khởi chạy:
docker compose up -d --build
```

Kiểm tra trạng thái container và health check:

```bash
docker compose ps
curl -s http://127.0.0.1:8787/health
```

### Bước 2: Triển khai Cloudflare Worker (API Gateway)

```bash
cd worker
npm install
# Cập nhật VPS_ORIGIN trong wrangler.toml (ví dụ domain Cloudflare Tunnel trỏ vào VPS)
npx wrangler secret put APP_ACCESS_TOKEN
npx wrangler secret put WORKER_SHARED_SECRET
npx wrangler secret put VPS_HMAC_SECRET
npx wrangler deploy
```

Kiểm tra qua Worker Gateway:

```bash
curl -s https://<worker-subdomain>.workers.dev/health
```
