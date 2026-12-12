"""KHON168 Studio — Trang quản trị Test Lab & Duyệt Khung nháp.

Chỉ hoạt động khi biến môi trường ``STUDIO_ADMIN_TOKEN`` được cấu hình.
Không bao giờ trả về API key hay secret. Ảnh test xử lý hoàn toàn trong RAM.
"""
from __future__ import annotations

import io
import re
import tempfile
from pathlib import Path

from PIL import Image

from .composition import _detect_slots_from_overlay, infer_slot_count

MAX_DRAFT_SIDE = 2400
DRAFT_NAME_RE = re.compile(r"^[a-zA-Z0-9_-]{2,80}$")


class StudioError(Exception):
    """Lỗi xác thực hoặc kiểm tra dữ liệu đầu vào trên Studio."""

    def __init__(self, status: int, code: str, message: str):
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message


def inspect_draft_frame(png_bytes: bytes, raw_name: str = "draft_frame") -> dict:
    """Phân tích file PNG khung nháp, đo kích thước và tự dò các ô ảnh trong suốt."""
    clean_name = re.sub(r"[^a-zA-Z0-9_-]+", "_", (raw_name or "draft_frame").strip()).strip("_") or "draft_frame"
    if not DRAFT_NAME_RE.match(clean_name):
        clean_name = "draft_frame"
    try:
        with Image.open(io.BytesIO(png_bytes)) as im:
            im.load()
            w, h = im.size
            if w > MAX_DRAFT_SIDE or h > MAX_DRAFT_SIDE or w < 200 or h < 200:
                raise StudioError(400, "invalid_draft_size", f"Kích thước khung phải trong khoảng 200..{MAX_DRAFT_SIDE}px.")
        with tempfile.NamedTemporaryFile(suffix=".png", delete=False) as tf:
            tf.write(png_bytes)
            tmp_path = Path(tf.name)
        try:
            expected = infer_slot_count(clean_name)
            _, slots, full_canvas = _detect_slots_from_overlay(tmp_path, expected)
        finally:
            tmp_path.unlink(missing_ok=True)
    except StudioError:
        raise
    except Exception as exc:
        raise StudioError(400, "invalid_draft_image", "File tải lên không phải ảnh PNG hợp lệ.") from exc

    return {
        "id": clean_name,
        "size": [w, h],
        "slotCount": len(slots),
        "slots": [list(s) for s in slots],
        "manifestEntry": {
            "size": [w, h],
            "slots": [list(s) for s in slots],
        },
    }


def render_studio_html() -> str:
    """Trả về giao diện web Test Lab & Duyệt Khung gọn nhẹ cho Admin."""
    return """<!doctype html>
<html lang="vi">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>KHON168 Studio • Test Lab</title>
<style>
  body{font-family:-apple-system,BlinkMacSystemFont,"Segoe UI",sans-serif;background:#0b0f19;color:#e2e8f0;margin:0;padding:24px;}
  .wrap{max-width:920px;margin:auto;display:grid;gap:16px;}
  .card{background:#131a2a;border:1px solid #26324d;border-radius:14px;padding:18px;}
  h1,h2{margin:0 0 10px 0;color:#fbbf24;}
  input,select,button{background:#0b0f19;color:#e2e8f0;border:1px solid #334155;border-radius:8px;padding:8px 12px;font-size:14px;}
  button{background:#f59e0b;color:#0b0f19;font-weight:700;cursor:pointer;border:none;}
  .row{display:flex;gap:10px;flex-wrap:wrap;align-items:center;}
  pre{background:#080b12;padding:12px;border-radius:8px;overflow:auto;font-size:12px;max-height:260px;}
  img{max-width:100%;max-height:360px;border-radius:10px;border:1px solid #334155;margin-top:10px;}
</style>
</head>
<body>
<div class="wrap">
  <div class="card">
    <h1>KHON168 Studio • Test Lab</h1>
    <div class="row">
      <input id="tok" type="password" placeholder="Nhập STUDIO_ADMIN_TOKEN..." style="min-width:260px">
      <button onclick="loadCatalog()">Kết nối &amp; Tải Catalog</button>
    </div>
    <p id="status" style="color:#94a3b8;margin-bottom:0;">Chưa kết nối.</p>
  </div>
  <div class="card">
    <h2>1. Test Filter / Khung trong RAM</h2>
    <div class="row">
      <input id="testImg" type="file" accept="image/png,image/jpeg,image/webp">
      <select id="presetSelect"><option value="digicam_ccd">digicam_ccd</option></select>
      <button onclick="runTest()">Chạy thử</button>
    </div>
    <img id="preview" style="display:none">
  </div>
  <div class="card">
    <h2>2. Duyệt Khung PNG Nháp (Tự dò Slot)</h2>
    <div class="row">
      <input id="draftImg" type="file" accept="image/png">
      <input id="draftName" placeholder="Tên ID (vd: pb_khung2_test)">
      <button onclick="inspectDraft()">Kiểm tra Slot</button>
    </div>
    <pre id="draftOut">{}</pre>
  </div>
</div>
<script>
const tokEl = document.getElementById("tok");
tokEl.value = sessionStorage.getItem("khon_studio_tok") || "";
function hdr(){ const t = tokEl.value.trim(); sessionStorage.setItem("khon_studio_tok", t); return {"X-Studio-Token": t}; }
async function loadCatalog(){
  const r = await fetch("/studio/api/summary", {headers: hdr()});
  const d = await r.json();
  if(!r.ok){ document.getElementById("status").textContent = "Lỗi: " + (d.error && d.error.message || r.status); return; }
  document.getElementById("status").textContent = `Templates: ${d.templateCount} • Local Filters: ${d.localFiltersCount} • AI: ${(d.aiProviders||[]).join(", ")||"off"}`;
  const sel = document.getElementById("presetSelect");
  sel.innerHTML = "";
  (d.testPresets || []).forEach(id => { const o = document.createElement("option"); o.value = id; o.textContent = id; sel.appendChild(o); });
}
async function runTest(){
  const f = document.getElementById("testImg").files[0];
  if(!f) return alert("Chọn ảnh test trước");
  const reader = new FileReader();
  reader.onload = async () => {
    const r = await fetch("/studio/api/test", {
      method:"POST",
      headers: Object.assign({"Content-Type":"application/json"}, hdr()),
      body: JSON.stringify({imageBase64: reader.result, presetId: document.getElementById("presetSelect").value})
    });
    const d = await r.json();
    if(!r.ok) return alert((d.error && d.error.message) || "Lỗi test");
    const img = document.getElementById("preview"); img.src = d.dataUrl; img.style.display = "block";
  };
  reader.readAsDataURL(f);
}
async function inspectDraft(){
  const f = document.getElementById("draftImg").files[0];
  if(!f) return alert("Chọn file PNG khung nháp");
  const reader = new FileReader();
  reader.onload = async () => {
    const r = await fetch("/studio/api/draft", {
      method:"POST",
      headers: Object.assign({"Content-Type":"application/json"}, hdr()),
      body: JSON.stringify({frameBase64: reader.result, name: document.getElementById("draftName").value || "draft_frame"})
    });
    const d = await r.json();
    document.getElementById("draftOut").textContent = JSON.stringify(d, null, 2);
  };
  reader.readAsDataURL(f);
}
</script>
</body>
</html>"""
