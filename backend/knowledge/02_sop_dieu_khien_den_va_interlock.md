---
title: SOP 02 — Cơ chế điều khiển đèn 3 tầng, Webster và Bộ khoá an toàn (Safety Interlock)
category: SOP
required_perm: assistant:use
---

# SOP 02 — Cơ chế điều khiển đèn 3 tầng, Webster và Bộ khoá an toàn

## 1. Kiến trúc điều khiển 3 tầng hoạt động như thế nào?

Hệ thống STCS tách biệt rõ tần suất ra quyết định và lớp bảo vệ cứng:

- **Tầng 3 — LLM Supervisor (Chu kỳ 30–60s hoặc khi có sự kiện đột biến)**:
  - Đọc ngữ cảnh tổng hợp (mật độ, hàng đợi m, thời gian chờ TB, xu hướng 5 phút, cảnh báo đang mở).
  - Chỉ đề xuất **chiến lược** (`BALANCED`, `PRIORITIZE_NS`, `PRIORITIZE_EW`, `PEAK_HOUR`, `INCIDENT_MODE`) và **trọng số hai trục** `weight_ns`, `weight_ew` trong miền `[0.5, 2.0]`, biên độ đổi mỗi lần tối đa `±0.5`, thời hạn hiệu lực `2–30 phút`.
  - Ở chế độ **Tư vấn (`ADVISORY`)**, đề xuất nằm ở trạng thái `PENDING` (hết hạn sau 120s) chờ Người vận hành duyệt. Ở chế độ **Tự động (`AUTONOMOUS`)**, đề xuất qua lớp kiểm tra `validate_proposal` sẽ tự áp dụng.
- **Tầng 2 — Thuật toán thích ứng Webster (`AdaptivePlanner`, cập nhật 1 Hz)**:
  - Quy đổi phương tiện sang **PCU** (ô tô con = `1.0`, xe máy = `0.3`, xe buýt = `2.5`, xe tải = `2.0`).
  - Tính tỷ số lưu lượng từng trục `y_i = max(q_i, Q_i * 3600 / C_prev) / s` (kẹp tổng `Y <= 0.90`).
  - Chu kỳ tối ưu Webster: `C0 = (1.5 * L + 5) / (1 - Y)` với `L = 2 * (yellow + all_red)`, kẹp trong `[cycle_min_s, cycle_max_s]`.
  - Phân bổ thời gian xanh có trọng số tầng 3: `g_ns = (C0 - L) * (w_ns * y_ns) / (w_ns * y_ns + w_ew * y_ew)`, kẹp trong `[min_green_s, max_green_s]` và giới hạn bước nhảy mỗi chu kỳ để tránh sốc lưu lượng.
  - **Thời điểm áp dụng**: Kế hoạch mới **chỉ áp dụng khi bắt đầu pha xanh kế tiếp**, không bao giờ cắt ngang pha đang chạy.
- **Tầng 1 — Safety Interlock & FSM (Kiểm tra mọi tick 100 ms)**:
  - Phủ quyết mọi lệnh vi phạm ma trận xung đột hoặc thời gian chuyển tiếp tối thiểu.

## 2. Giải thích các trạng thái lệnh điều khiển thường gặp

### Vì sao lệnh chuyển pha báo `SCHEDULED` (Đã xếp lịch) thay vì đổi đèn ngay?
- Theo quy tắc **Xanh tối thiểu (`Min Green`, mặc định 10s, giới hạn cứng ≥ 5s)**: đèn xanh của một pha không bao giờ bị ngắt sớm hơn `min_green_s` để tránh dòng xe phanh gấp gây va chạm liên hoàn.
- Nếu Người vận hành bấm *Chuyển pha kế tiếp (`NEXT_PHASE`)* khi pha hiện tại mới xanh được 4s (trong khi `min_green = 10s`), FSM sẽ trả trạng thái **`SCHEDULED`** và tự động bắt đầu chuyển sang đèn Vàng ngay tại giây thứ 10 (`eta_s = 6s`).

### Trình tự chuyển pha an toàn bắt buộc diễn ra như thế nào?
Mọi sự chuyển đổi giữa Trục Bắc–Nam (`PHASE_1`) và Trục Đông–Tây (`PHASE_2`) — dù do AI, lịch cố định hay lệnh khẩn cấp — đều **bắt buộc** đi qua đầy đủ 3 bước:
1. Kết thúc `GREEN` của pha hiện tại (sau khi đủ `min_green_s`).
2. **`YELLOW_CLEARANCE` (Đèn vàng ≥ 3 giây)**: Báo hiệu dừng trước vạch cho xe đang tới.
3. **`ALL_RED_CLEARANCE` (Toàn đỏ ≥ 2 giây)**: Cả 4 hướng Bắc, Nam, Đông, Tây đều ĐỎ để giải phóng hoàn toàn xe còn kẹt trong lòng nút giao.
4. Bật `GREEN` cho pha kế tiếp.

## 3. Hướng dẫn thao tác Giữ xanh khẩn cấp (Ưu tiên đoàn xe / Cứu hộ)

- Tại khu vực **Ưu tiên khẩn cấp** trên bảng điều khiển phải, Người vận hành có thể chọn giữ xanh trực tiếp cho **Bắc–Nam** (`phase_id = 1`) hoặc **Đông–Tây** (`phase_id = 2`) trong `30s`, `60s`, `120s` hoặc giữ đến khi bấm **Bỏ giữ (`RELEASE_HOLD`)**.
- Nếu trục cần ưu tiên đang ĐỎ, hệ thống vẫn phải hoàn tất `Min Green` của trục kia rồi đi qua **Vàng (3s) → Toàn đỏ (2s)** trước khi bật và khoá XANH cho hướng khẩn cấp.
- Qua Chatbox Trợ lý, người có quyền `signal:control` / `llm:supervise` có thể yêu cầu bằng ngôn ngữ tự nhiên; trợ lý sẽ tạo thẻ **`propose_action`** (hiệu lực chờ xác nhận 5 phút) và lệnh **chỉ thực sự chạy sau khi người dùng bấm nút "Xác nhận thực thi"**.
