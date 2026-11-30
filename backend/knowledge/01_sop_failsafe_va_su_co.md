---
title: SOP 01 — Quy trình xử lý chế độ FAILSAFE và sự cố thiết bị
category: SOP
required_perm: assistant:use
---

# SOP 01 — Quy trình xử lý chế độ FAILSAFE và sự cố thiết bị

## 1. Khi nào nút giao tự động chuyển sang FAILSAFE?

Trong hệ thống STCS, trạng thái `FAILSAFE` là cơ chế an toàn bắt buộc (NFR07) và **có tính chất chốt (latching)**. Nút giao đang chạy ở chế độ `AUTO` sẽ tự động chuyển sang `FAILSAFE` trong vòng tối đa **3 giây** khi xảy ra một trong các sự cố sau:

1. **Mất tín hiệu Camera (`CAMERA OFFLINE`)**: Bất kỳ camera hướng nào đang bật (`is_enabled=true`) bị mất kết nối quá `camera_timeout_s = 3.0s` (mất luồng RTSP/HTTP hoặc lỗi nguồn ghi hình).
2. **Lỗi thuật toán nhận diện (`VISION FAULT`)**: Mô-đun nhận diện phương tiện gặp ngoại lệ `VisionAlgorithmError` hoặc không trả kết quả hợp lệ.
3. **Mất kết nối Tủ điều khiển đèn (`CONTROLLER OFFLINE / TIMEOUT`)**: Không nhận được tín hiệu heartbeat hoặc ACK từ adapter tủ điều khiển quá `controller_timeout_s = 3.0s`.
4. **Vi phạm Bộ khoá an toàn (`InterlockViolation`)**: Trạng thái đầu ra vi phạm ma trận xung đột hoặc trình tự chuyển tiếp bắt buộc.

## 2. Hành vi của hệ thống khi đang ở FAILSAFE

- **Khoá chế độ tự động (`auto_locked = true`)**: Mọi kế hoạch thời gian xanh từ thuật toán Webster (tầng 2) và chiến lược trọng số từ LLM Supervisor (tầng 3) đều bị **huỷ bỏ ngay lập tức** và đưa về cân bằng (`BALANCED`, `1.0 / 1.0`).
- **Chiến lược đèn dự phòng (`failsafe_strategy`)**:
  - Nếu sự cố là mất camera hoặc lỗi nhận diện nhưng tủ điều khiển vẫn khoẻ: đèn chạy theo cấu hình `failsafe_strategy` của nút giao — thường là **`FIXED_TIME`** (chu kỳ cố định chuẩn đã phê duyệt) hoặc **`FLASHING_YELLOW`**.
  - Nếu sự cố là **lỗi tủ điều khiển (`CONTROLLER`)**: hệ thống buộc chuyển về **`FLASHING_YELLOW`** (nháy vàng toàn nút giao) qua bước đệm an toàn và phát cảnh báo mức `CRITICAL`.
- **Chốt an toàn (Latching)**: Kể cả khi camera hoặc mạng tự có tín hiệu trở lại (`ONLINE`), nút giao **KHÔNG tự động quay lại `AUTO`**. Người vận hành có quyền `signal:mode` bắt buộc phải kiểm tra và bấm xác nhận khôi phục.

## 3. Quy trình 5 bước khôi phục khỏi FAILSAFE (Dành cho Người vận hành / Quản trị viên)

1. **Bước 1 — Xác định nguyên nhân gốc**:
   - Mở trang *Cảnh báo & Sự cố* (hoặc hỏi Trợ lý vận hành `list_active_alerts`) để kiểm tra thiết bị nào đang báo `OPEN` (`CAMERA`, `CONTROLLER` hay `VISION`).
2. **Bước 2 — Kiểm tra kết nối vật lý / luồng video**:
   - Vào *Nút giao & Cấu hình* → bấm **Ping Camera** hoặc **Ping Bộ điều khiển** để kiểm tra độ trễ và trạng thái thực tế.
   - Đảm bảo toàn bộ các camera đang kích hoạt đều đã về trạng thái `ONLINE` và `health_issues` trống.
3. **Bước 3 — Xác nhận xử lý sự cố (Acknowledge & Resolve)**:
   - Tại tab *Sự cố thiết bị*, bấm **Tiếp nhận (Ack)** và ghi chú nguyên nhân khắc phục khi đóng sự cố (`Resolve`).
4. **Bước 4 — Thoát chốt FAILSAFE (`Recover`)**:
   - Trên bảng *Điều khiển tín hiệu* tại màn hình *Giám sát & Điều khiển*, bấm nút **Khôi phục khỏi Fail-safe** (API `POST /api/signals/{iid}/recover`), nhập mã nút giao xác nhận và nêu lý do khôi phục.
   - Nếu vẫn còn thiết bị lỗi (`health_issues` khác rỗng), hệ thống sẽ từ chối khôi phục để đảm bảo an toàn.
5. **Bước 5 — Giám sát 2 chu kỳ đầu sau khôi phục**:
   - Theo dõi tối thiểu 2 chu kỳ đèn liên tiếp sau khi về `AUTO` hoặc `FIXED_TIME`, kiểm tra lại chế độ của *LLM Supervisor* (nếu trước đó dùng `ADVISORY` hoặc `AUTONOMOUS`).
