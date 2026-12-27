# Tool theo dõi Đặt vé CTSV HUST -> Telegram (Bản Tắt Máy Vẫn Báo Liên Tục Về Điện Thoại)

Bản này được thiết kế tối ưu cho trường hợp **bạn tắt máy tính**:
- **GitHub Actions** tự chạy ngầm trên cloud mỗi **5 phút** (vào phút lẻ để né hàng đợi).
- Ngay khi phát hiện sự kiện mới trên `ctsv.hust.edu.vn/dat-ve`:
  - Gửi tin nhắn cảnh báo ngay lập tức kèm nút **🎟 Mở trang Đặt vé ngay**.
  - **Tự động nhắn nhắc liên tục mỗi 20 giây** (trong ~3 phút đầu ngay trong lần chạy đó).
  - Nếu bạn vẫn chưa tắt, trạng thái `active_alarm` được lưu vào `state.json` để **các lần chạy tiếp theo tiếp tục nhắc về điện thoại** cho đến khi bạn nhắn **`/stop`** (hoặc `ok`, `tắt`) vào bot Telegram trên điện thoại!
  - Có trần an toàn 20 lần nhắc để không bị Telegram giới hạn tốc độ.

## Cấu trúc thư mục
- `watcher.py` — Script chính (chế độ `--cloud-alarm` cho GitHub Actions + tuỳ chọn `--loop` nếu muốn chạy trên máy).
- `.github/workflows/watch.yml` — Workflow GitHub Actions đã bật sẵn `--cloud-alarm`.
- `state.json` — Lưu sự kiện đã thấy & trạng thái báo động.
- `requirements.txt` — Thư viện Python.
- `run_fast_windows.bat` — File phụ nếu lúc nào bạn muốn bật máy quét sát 20s/lần.

---

## Cách cài đặt (chỉ làm 1 lần, khoảng 5 phút)

### 1. Tạo Bot Telegram & lấy Chat ID
1. Mở Telegram, tìm **@BotFather** → gửi `/newbot` → lấy `TELEGRAM_BOT_TOKEN`.
2. Nhắn 1 tin bất kỳ cho bot vừa tạo, rồi mở:
   `https://api.telegram.org/bot<TOKEN>/getUpdates`
   để lấy `TELEGRAM_CHAT_ID` (hoặc hỏi `@userinfobot`).

### 2. Đẩy lên GitHub Private
1. Tạo 1 repo GitHub **Private**.
2. Upload toàn bộ file trong gói này (lưu ý phải có thư mục ẩn `.github/workflows/watch.yml`).
3. Vào **Settings → Secrets and variables → Actions** → thêm 2 Secrets:
   - `TELEGRAM_BOT_TOKEN`
   - `TELEGRAM_CHAT_ID`

### 3. Chạy thử
Vào tab **Actions → Watch HUST CTSV Dat Ve → Run workflow** → chọn `send_test = true` → kiểm tra điện thoại nhận tin test là xong!

### 4. Mẹo để đỡ trễ lịch GitHub Actions (khuyên làm)
Đăng ký miễn phí trên [cron-job.org](https://cron-job.org/) và tạo 1 job chạy mỗi **5 phút** gọi API kích hoạt đúng giờ:
- **URL:** `https://api.github.com/repos/<TEN_GITHUB>/<TEN_REPO>/actions/workflows/watch.yml/dispatches`
- **Method:** `POST`
- **Headers:** `Authorization: Bearer <GITHUB_TOKEN>`, `Accept: application/vnd.github+json`, `Content-Type: application/json`
- **Body:** `{"ref": "main"}`

---

## Cách tắt báo động khi nhận được tin trên điện thoại
Chỉ cần nhắn **`/stop`** (hoặc `ok`, `tắt`) vào khung chat với bot trên điện thoại. Lần kiểm tra tiếp theo (hoặc ngay trong đợt nhắc 20s), bot sẽ trả lời **🔕 Đã tắt báo động!** và quay lại theo dõi bình thường.
