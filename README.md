# 247stream — Broadcast Playout Server v2.0 (Pure Python)

Hệ thống máy phát truyền hình 1 kênh kiểu **Etere** chạy **100% Python (không cần Docker)**, tối ưu cho **Altare free tier (`125%` CPU, `4 GB` RAM)** hoặc bất kỳ Linux VPS nào.

## Tính năng chính
- **Etere-style Rundown / Playlist Automation:** Kéo-thả sắp xếp, chế độ phát `sequential` / `hard` / `soft`, tự động lặp `SLATE_FILLER` khi lỗi hoặc hết lịch, nhật ký `As-Run Log`.
- **Live Ingest (RTMP/RTMPS & SRT):** Tích hợp **MediaMTX** (tự tải & giám sát bằng Python), xác thực Stream Key qua webhook, **Cắt nóng (Live Cutover)** thủ công hoặc `auto_on_connect` không làm đứt kết nối ra các nền tảng đích.
- **Media Asset Management (MAM):** Tải file cục bộ, quét metadata bằng `ffprobe`, kéo file từ **Google Drive** (kèm quản lý dung lượng đĩa LRU), kéo URL `HTTP/RTSP/HLS`, chuẩn hóa `1080p25/30` giảm tải CPU.
- **Dynamic Graphic Engine (CG):** Render native cực nhẹ bằng `FFmpeg` + `libass` (tiếng Việt UTF-8): **Đồng hồ LIVE**, **Chữ chạy Ticker**, **Lower-Third**, **Breaking News**, **Logo/APNG/WebM** — kèm trình **HTML/CSS/JS on-demand cache** (`Playwright` tùy chọn).
- **Ad Insertion / Traffic & SCTE-35:** Block quảng cáo theo thời lượng, tự động bù filler, gắn tag **`#EXT-X-CUE-OUT` / `#EXT-X-CUE-IN`** + **`#EXT-X-DATERANGE SCTE35`** trên HLS và bộ sinh section **SCTE-35 `splice_insert` (`0xFC`)** cho MPEG-TS/SRT.
- **Multi-Destination Fan-out (`-c copy`):** Đẩy đồng thời YouTube, Facebook, Twitch, Custom RTMP/RTMPS & SRT từ 1 luồng Master duy nhất với tự động kết nối lại (exponential backoff).
- **Altare Watchdog & RBAC:** Giám sát CPU/RAM/Đĩa/Encode Speed qua WebSocket, nút hạ tải khẩn cấp `720p25` / `Passthrough`, phân quyền 4 vai trò (`admin`, `operator`, `editor`, `viewer`), sao lưu mã hóa **Fernet PBKDF2**.

## Cài đặt & Chạy (Pure Python)

```bash
# 1. Cài ffmpeg trên máy chủ (Ubuntu/Debian)
sudo apt-get update && sudo apt-get install -y ffmpeg

# 2. Cài thư viện Python
pip install -r requirements.txt

# 3. (Tùy chọn) Tạo file cấu hình từ mẫu — nếu bỏ qua, hệ thống tự sinh SECRET_KEY bền vững
#    và tự nhận port từ biến SERVER_PORT / PORT / HTTP_PORT của Altare!
cp .env.example .env

# 4. (Tùy chọn) Di chuyển dữ liệu từ streams.json cũ
python scripts/migrate_legacy.py

# 5. Khởi chạy (dùng `python run.py` hoặc `python app.py` đều được)
python run.py
```

> **Deploy 1-click trên Altare / Pterodactyl:** Chỉ cần chọn file chạy là `run.py` (hoặc `app.py`) — không cần tạo `.env` thủ công lần đầu. Khi cần mở cổng nhận đẩy RTMP/SRT từ OBS, hãy gán `RTMP_PORT` / `SRT_PORT` theo allocation của panel. Giao diện MCR mặc định dùng **Light Mode** sắc nét.

Đăng nhập lần đầu tại `http://<host>:<HTTP_PORT>` với `admin / Admin@123` (hãy đổi mật khẩu ngay).

### Tùy chọn: Bật render HTML/CSS/JS on-demand cho CG
```bash
pip install playwright
playwright install chromium
```
> **Lưu ý trên Altare `125%` CPU:** Chỉ nên dùng `CG_BACKEND=native` hoặc `html_ondemand` (render 1 lần ra PNG cache rồi tắt Chromium ngay), tránh chạy Chromium live liên tục.

## Chạy kiểm thử tự động
```bash
pytest -v
```
