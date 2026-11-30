---
name: cross-chat-context
description: >-
  Tra cứu, đọc lại lịch sử, tìm kiếm từ khoá và đồng bộ công việc giữa các phiên chat
  trong project tramiune005_bot_train_trade. Kích hoạt skill này khi người dùng hỏi
  "chat kia đang làm gì", "chiến lược vừa tìm ra thế nào", hoặc khi cần kiểm tra chi tiết
  báo cáo/script từ một cuộc trò chuyện khác.
---

# Đồng bộ & Tra cứu Liên Chat (`tramiune005_bot_train_trade`)

Mỗi lượt hội thoại trong project này đã được hook `.agents/hooks.json` tự động đính kèm tóm tắt trực tiếp của các chat khác. Khi cần **tra cứu sâu hơn** hoặc **ghi lại công việc đã hoàn thành**, sử dụng các công cụ có sẵn dưới đây:

## 1. Liệt kê tất cả các phiên chat trong Project

```bash
python3 .agents/scripts/inspect_chat.py --list
```

## 2. Đọc các bước trao đổi & tác vụ gần nhất của một chat cụ thể

Truyền `conversation_id` (hoặc 8 ký tự đầu, ví dụ `921139ef`):

```bash
python3 .agents/scripts/inspect_chat.py --tail 921139ef -n 20
```

## 3. Tìm kiếm từ khoá xuyên suốt mọi cuộc trò chuyện trong Project

Dùng khi cần tìm lại kết quả backtest, thông số chiến lược, câu lệnh VPS (`165.101.46.68`) hay đoạn sửa lỗi từng làm ở các chat khác:

```bash
python3 .agents/scripts/inspect_chat.py --search "từ khoá cần tìm" -n 10
```

## 4. Xem danh sách file/artifact & script `scratch/` trong một chat

```bash
python3 .agents/scripts/inspect_chat.py --artifacts 921139ef
```

## 5. Ghi nhận công việc mới hoàn thành vào Nhật ký chung

Sau khi hoàn tất nghiên cứu hoặc thay đổi đáng kể (tìm ra chiến lược mới, fix bug, deploy VPS/GitHub), luôn cập nhật `.agents/memory/WORKLOG.md`:

```bash
python3 .agents/scripts/log_work.py "Tiêu đề công việc" "Chi tiết kết quả, file đã sửa, commit hash, trạng thái deploy"
```
