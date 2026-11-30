# Quy chuẩn & Ngữ cảnh Chung — Project `tramiune005_bot_train_trade`

Tài liệu này được nạp tự động cho **mọi phiên chat** trong `/Users/finn/Documents/WEB/tramiune005_bot_train_trade` để các chat luôn hiểu nhau, nắm rõ kiến trúc bot thực chiến, kết quả nghiên cứu định lượng và biết những việc các chat khác đã/đang làm (kể cả sau khi nén ngữ cảnh `/compact`).

---

## 1. Hệ thống Bot Thực Chiến & Hạ tầng VPS

- **Repo Local**: `/Users/finn/Documents/WEB/tramiune005_bot_train_trade` (GitHub nhánh `main`).
- **VPS Production Đang Chạy Thật**:
  - **IP**: `165.101.46.68` (user `root`). *(Lưu ý: Tuyệt đối không commit mật khẩu thô mới lên Git. Nếu phiên chat bị nén ngữ cảnh quên cách gọi SSH/expect vào VPS `165.101.46.68`, hãy chạy `python3 .agents/scripts/inspect_chat.py --search "165.101.46.68"` để xem lại mẫu lệnh kết nối).*
  - **Kiến trúc Dual-Bot trên 1 tài khoản Binance USD-M Futures** (chia vốn qua `VirtualWallet`):
    1. **`bot-xrp` (PM2 `bot-xrp`)**:
       - Thư mục trên VPS: `/root/bot_xrp/web_app/backend` (`BOT_MODE=XRP`, Uvicorn port `8000`, Web UI Nginx cổng `:81`, DB: `/root/bot_xrp/web_app/backend/trading_bot.db`).
       - Chiến lược: **`XRP/USDT` 5m Nadaraya-Watson + RSI + Bộ lọc Đa Khung 1H** (`web_app/backend/engine/strategies/xrp_nada_final.py`).
       - Logic: Quét biên Nadaraya-Watson `5m` (`h=8, mult=3.0`), `RSI(14) <= 20` (Long) hoặc `>= 80` (Short), `Volume < 2.4x SMA20`, `SL = 0.75%`, `TP = 11.25% (RR 15)`. Riêng chiều **LONG** bắt buộc thoả thêm 3 bộ lọc `1H`: `SOL 1H Close < EMA20`, `XRP 1H Close < EMA100`, `XRP 5m ATR(14) <= 1.0%`.
    2. **`bot-sol` (PM2 `bot-sol`)**:
       - Thư mục trên VPS: `/root/bot_sol/web_app/backend` (`BOT_MODE=SOL`, Uvicorn port `8001`, Web UI Nginx cổng `:82`, DB: `/root/bot_sol/web_app/backend/trading_bot.db`).
       - Chiến lược: **`SOL/USDT` 4H Supertrend (`ATR 17, Factor 4.4`)** (`web_app/backend/engine/strategies/sol_supertrend.py`).
       - Logic: Đánh đảo chiều liên tục (`LONG` $\leftrightarrow$ `SHORT`) ngay khi đóng nến `4H` có tín hiệu lật Supertrend; luôn treo lệnh bảo hiểm cứng `STOP_MARKET` cách `15%` trên sàn Binance (`take_profit = 0.0`, thoát lệnh và đảo chiều khi nến `4H` đóng cửa vượt mốc Supertrend).

---

## 2. Bản đồ Codebase

- **Backend (`web_app/backend/`)**:
  - `ws_engine.py` & `main.py`: FastAPI server + luồng theo dõi đóng nến thời gian thực (độ trễ phát hiện đóng nến `~1s` kèm fallback `500ms`).
  - `engine/trader.py`: Bộ máy thực thi lệnh (`Trader`), quản lý `VirtualWallet`, đồng bộ vị thế & lệnh `STOP_MARKET` (`algoId`) với Binance, xử lý đóng vị thế cũ trước khi mở vị thế đảo chiều, cập nhật `trading_bot.db`.
  - `engine/exchange.py`: Lớp giao tiếp CCXT Binance USD-M Futures.
  - `engine/strategies/`: Các module chiến lược (`xrp_nada_final.py`, `sol_supertrend.py`, `doge_3m_degen.py`, v.v.).
- **Frontend (`web_app/frontend/src/`)**:
  - `App.tsx`, `components/ChartWidget.tsx`, `components/ControlPanel.tsx`, `components/TradeHistory.tsx`, `components/VirtualWalletBar.tsx`: Giao diện theo dõi biểu đồ chỉ báo riêng theo từng bot (Nadaraya-Watson cho XRP, Supertrend cho SOL), quản trị rủi ro (`risk_pct`) và phân bổ ví ảo.
- **Kho Dữ liệu & Công cụ Kiểm định Định lượng**:
  - `data/futures_um/`: Dữ liệu nến `1m` & lịch sử `fundingRate` thực tế từ `09/2022` đến nay của `14` đồng coin thanh khoản cao nhất Binance USD-M Futures (`BTC, ETH, SOL, BNB, XRP, DOGE, ADA, AVAX, LINK, LTC, ATOM, DOT, NEAR, BCH`).
  - `.agents/skills/honest-backtest/`: Bộ quy chuẩn và thư viện `bt_harness.py` phục vụ kiểm toán chiến lược trung thực.

---

## 3. Quy tắc Kỹ thuật & Kiểm định Chiến lược (Bắt buộc nhớ)

1. **Chuẩn `honest-backtest` (Không bao giờ báo số ảo)**:
   - Khi chạy backtest, tối ưu TP/SL hoặc nghiên cứu chiến lược mới (đặc biệt là scalping khung nhỏ `1m/3m/5m/15m/30m`), **bắt buộc** đọc và tuân thủ `.agents/skills/honest-backtest/SKILL.md`.
   - **Chi phí thực tế bắt buộc trừ đủ**:
     - Lệnh Market (Taker VIP0): `0.05%` phí + `0.02%` trượt giá = **`0.07%/chiều`** (`0.14%` khứ hồi).
     - Lệnh Limit (Maker Post-Only): **`0.02%/chiều`**, và **chỉ được tính khớp khi giá nến `1m` đi xuyên qua giá Limit** (không khớp trong cùng nến phát tín hiệu).
     - Cộng/trừ **Funding Rate 8h thực tế** theo đúng dấu thời gian giữ lệnh.
   - **Nội nến `1m` & Không nhìn trước tương lai**: Quyết định tín hiệu trên nến đã đóng, vào lệnh tại `open` nến kế tiếp; kiểm tra chạm TP/SL trên dữ liệu `1m` (nếu cùng 1 nến `1m` chạm cả TP lẫn SL thì tính **SL khớp trước**; nếu gap qua SL thì khớp tại giá `open`).
   - **Chống Overfitting**: Luôn tách cứng **In-Sample (`2022-09` $\rightarrow$ `2024-12`)** để chọn tham số và kiểm chứng độc lập trên **Out-of-Sample (`2025-01` $\rightarrow$ `2026-11`)**, kèm kiểm tra vùng lân cận tham số (plateau) và đường cơ sở ngẫu nhiên (random permutation baseline).
2. **An toàn Tuyệt đối cho Bot Live trên VPS**:
   - Không tự ý thay đổi thông số chiến lược đang chạy, huỷ lệnh bảo hiểm `STOP_MARKET` hay ghi đè `trading_bot.db` trên VPS khi người dùng chưa yêu cầu rõ ràng.
   - Luôn sao lưu `trading_bot.db` trước mọi thao tác ghi/sửa DB trên VPS.

---

## 4. Giao thức Phối hợp Liên Chat (Cross-Chat Sync)

Project này được gắn **Lifecycle Hooks** (`.agents/hooks.json` $\rightarrow$ `.agents/scripts/sync_chats.py`) tự động đính kèm bản tin `[ĐỒNG BỘ LIÊN CHAT]` vào đầu mỗi lượt hội thoại:

1. **Đọc trạng thái trước khi hành động**:
   - Luôn xem phần `[ĐỒNG BỘ LIÊN CHAT]` để biết các phiên chat khác (như chat chính `921139ef` — **All**) đang chạy song song hay vừa làm xong việc gì, đang chạy vòng backtest/nghiên cứu nào, file nào vừa được chỉnh sửa, tránh giẫm chân nhau hoặc thao tác trùng trên VPS.
   - Đọc thêm `.agents/memory/WORKLOG.md` khi cần xem dòng thời gian các mốc nghiên cứu và cập nhật bot lớn.
2. **Tra cứu sâu lịch sử hoặc kết quả từ chat khác khi cần**:
   - Nếu người dùng nhắc tới một chiến lược, con số thống kê, sổ tay nghiên cứu hay đoạn sửa lỗi ở chat khác mà bản tóm tắt tự động chưa đủ chi tiết, hãy kích hoạt skill `cross-chat-context` hoặc chạy:
     - `python3 .agents/scripts/inspect_chat.py --list` *(xem danh sách các chat trong project)*
     - `python3 .agents/scripts/inspect_chat.py --search "<từ khoá>"` *(tìm kiếm toàn văn xuyên suốt mọi chat)*
     - `python3 .agents/scripts/inspect_chat.py --tail <conversation_id> -n 15` *(đọc các bước trao đổi & tác vụ gần nhất của 1 chat cụ thể, ví dụ `921139ef`)*
     - `python3 .agents/scripts/inspect_chat.py --artifacts <conversation_id>` *(xem danh sách báo cáo/sổ tay/script nghiên cứu trong thư mục brain của chat đó)*
3. **Ghi lại việc đã làm**:
   - Sau khi hoàn tất một thay đổi hoặc phát hiện quan trọng (tìm ra chiến lược mới, cập nhật bot/VPS, sửa lỗi UI/Backend...), hãy lưu vào nhật ký chung bằng lệnh:
     ```bash
     python3 .agents/scripts/log_work.py "Tiêu đề ngắn gọn" "Chi tiết kết quả, file đã sửa, commit hash hoặc trạng thái VPS"
     ```
   - Việc ghi log này giúp mọi chat mở sau hoặc chạy song song nắm bắt ngay lập tức mà người dùng không phải nhắc lại.
