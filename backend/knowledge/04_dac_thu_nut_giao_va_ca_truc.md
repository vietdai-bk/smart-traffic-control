---
title: SOP 03 — Sổ tay ca trực, ngưỡng mật độ và phân quyền vận hành STCS
category: OPERATIONS
required_perm: assistant:use
---

# SOP 03 — Sổ tay ca trực, đánh giá mật độ và phân quyền vận hành

## 1. Cách tính chỉ số mật độ và ngưỡng cảnh báo ùn tắc

Tại mỗi nhánh hướng (`NORTH`, `SOUTH`, `EAST`, `WEST`), hệ thống đo lường liên tục trong vùng quan sát **ROI**:

- **Độ chiếm dụng mặt đường (`Occupancy`)**: Tổng chiều dài phương tiện trong ROI chia cho `(chiều dài ROI × số làn)`.
- **Chiều dài hàng đợi (`Queue length`, mét)**: Khoảng cách tính từ vạch dừng tới phương tiện đang dừng/bò chậm (`v < 1.5 m/s`) xa nhất trong đoàn xe chờ liên tục.
- **Chỉ số mật độ tổng hợp (`Density Index`, thang 0–100%)**:
  `Density = 100 * min(1, 0.55 * (Occupancy / 0.6) + 0.45 * (Queue / ROI_length))`
- **Phân cấp 3 mức tình trạng giao thông**:
  1. **`LOW` (Thông thoáng)**: Nhỏ hơn ngưỡng trung bình (`density_medium`, mặc định `40%`).
  2. **`MEDIUM` (Đông đúc)**: Từ ngưỡng `density_medium` đến dưới `density_high` (mặc định `40% – 70%`).
  3. **`HIGH` (Ùn tắc)**: Từ ngưỡng `density_high` (`≥ 70%`) trở lên. Khi duy trì liên tục vượt thời gian giữ cảnh báo (`alert_hold_s`, mặc định `8–15s`) kèm cơ chế trễ (hysteresis) chống nhấp nháy, hệ thống phát cảnh báo `CONGESTION` và kích hoạt sớm LLM Supervisor.

## 2. Bảng phân quyền 4 vai trò trong ca trực (RBAC)

| Vai trò | Quyền được phép | Giới hạn cần nhớ |
| :--- | :--- | :--- |
| **Quản trị viên (`ADMIN`)** | Toàn quyền hệ thống: điều khiển đèn, duyệt LLM, cấu hình nút giao/camera/ROI, quản lý tài khoản, xem nhật ký, quản trị Kho tri thức RAG | Cẩn trọng khi sửa ràng buộc an toàn (`min_green`, `yellow`, `all_red`) |
| **Người vận hành (`OPERATOR`)** | Xem camera trực tiếp, điều khiển đèn thủ công, chuyển chế độ `AUTO`/`MANUAL`/`FIXED_TIME`, duyệt đề xuất LLM Supervisor, tiếp nhận/xử lý cảnh báo, dùng Trợ lý & Báo cáo AI | Không được sửa cấu hình nút giao/camera hoặc quản lý tài khoản người dùng |
| **Người quản lý (`MANAGER`)** | Giám sát trực tiếp, xem thống kê & đánh giá trước/sau AI, sinh báo cáo AI, tra cứu nhật ký hoạt động (`audit:view`) & quyết định LLM | **Chỉ đọc** đối với điều khiển đèn — không được chuyển pha, đổi chế độ hay duyệt lệnh điều khiển |
| **Người xem dữ liệu (`VIEWER`)** | Xem thống kê lưu lượng, xem cảnh báo, hỏi Trợ lý số liệu & quy định chung | Không được xem luồng camera trực tiếp (`live:view`), không xem cấu hình chi tiết (`config:view`), không điều khiển đèn |

## 3. Quy trình bàn giao ca trực và lập báo cáo định kỳ

1. **Đầu ca trực**:
   - Kiểm tra bảng tổng quan tất cả nút giao (`list_intersections`): xác nhận số camera `ONLINE / tổng`, trạng thái kết nối tủ điều khiển và chế độ hiện hành (`AUTO` hay `FIXED_TIME`).
   - Rà soát các cảnh báo ùn tắc hoặc sự cố thiết bị tồn đọng từ ca trước.
2. **Trong giờ cao điểm (07:00–09:00 và 16:30–19:00)**:
   - Ưu tiên đặt nút giao ở chế độ **`AUTO`** kết hợp LLM Supervisor ở **`ADVISORY`** (hoặc `AUTONOMOUS` nếu đã được Quản trị viên phê duyệt).
   - Khi một trục có hàng đợi vượt 80% chiều dài ROI mà trục cắt ngang thông thoáng, có thể duyệt đề xuất `PRIORITIZE_NS` / `PRIORITIZE_EW` hoặc dùng lệnh ưu tiên có thời hạn `5–15 phút`.
3. **Cuối ca trực**:
   - Mở *Trợ lý AI & Báo cáo* → tab *Báo cáo tự động* → chọn khoảng thời gian **6 giờ** hoặc **24 giờ** → bấm **Sinh báo cáo**, kiểm tra đối chiếu các con số lưu lượng, phần trăm cải thiện thời gian chờ giữa `AUTO` và `FIXED_TIME`, sau đó tải tệp `.md` lưu hồ sơ bàn giao ca.
