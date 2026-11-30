# Bot LINK 30m (`bot_link`) — Hoàn toàn độc lập

Thư mục này chứa toàn bộ mã nguồn của **Bot #3 (`LINK/USDT 30m + Lọc Funding`)**, được tách riêng 100% khỏi `web_app/` (`bot-sol` & `bot-xrp`) để đảm bảo **0% ảnh hưởng** đến 2 bot đang chạy live.

## Chiến lược (đã kiểm toán `honest-backtest` đến `27/11/2026`)
- **Cặp / Khung:** `LINK/USDT` USD-M Futures, nến đóng `30m` (nạp `1,500` nến ~31 ngày).
- **Tín hiệu vào lệnh:** Nadaraya-Watson causal (`h=8.0, mult=3.0, window=500, MAE=499`) cắt xuyên biên + `RSI(14) < 30 / > 70` + `Volume <= 2.4 × SMA20`.
- **Lọc Funding Crowding (có công tắc bật/tắt trên UI):**
  - `LONG` khi kỳ Funding 8h gần nhất `<= +0.0105%`
  - `SHORT` khi kỳ Funding 8h gần nhất `>= +0.0095%`
- **Khớp & Quản trị lệnh:** Vào lệnh `MARKET` (tránh bỏ lỡ TP `+12R`), `SL` cứng `2.0%` (`STOP_MARKET`), `TP` cứng `24.0%` (`LIMIT` Maker `0.02%`, `reduceOnly`). Tối đa 1 vị thế tại 1 thời điểm.

## An toàn mặc định
- Luôn khởi động ở trạng thái **`STOPPED`** và chế độ **`PAPER` (giả lập 100% trên giá thật Binance, KHÔNG bắn lệnh sàn)**.
- Hỗ trợ tính vốn **tách riêng hoàn toàn (`FIXED_USD`)** hoặc chia **`%` tổng ví Binance (`ALLOC_PCT`)**.
- Khi ở chế độ `LIVE`, mọi thao tác đặt/hủy/đóng lệnh chỉ tác động duy nhất lên cặp **`LINKUSDT`**.

## Chạy thử chế độ PAPER ngay trên máy Local (Mac)
```bash
cd /Users/finn/Documents/WEB/tramiune005_bot_train_trade/bot_link/backend
../../web_app/backend/.venv/bin/uvicorn main:app --host 127.0.0.1 --port 8002
```
Sau đó mở trình duyệt tại: `http://127.0.0.1:8002`

## Triển khai độc lập lên VPS (chỉ làm khi bạn xác nhận đã kiểm tra kỹ)
- Upload duy nhất thư mục `bot_link/` lên `/root/bot_link`
- Tạo `/root/bot_link/backend/.env` điền `BINANCE_API_KEY`, `BINANCE_SECRET_KEY`, `TELEGRAM_*`
- Chạy PM2 riêng: `pm2 start /root/bot_sol/web_app/backend/.venv/bin/uvicorn --name bot-link -- main:app --host 127.0.0.1 --port 8002`
- Tạo Nginx proxy cổng `:83` $\rightarrow$ `http://127.0.0.1:8002`
