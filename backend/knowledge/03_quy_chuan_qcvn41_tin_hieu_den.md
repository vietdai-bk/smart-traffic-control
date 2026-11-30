---
title: Quy chuẩn QCVN 41 & Nguyên tắc an toàn tín hiệu đèn giao thông đô thị
category: REGULATION
required_perm: assistant:use
---

# Quy chuẩn kỹ thuật QCVN 41 về tín hiệu đèn giao thông đường bộ (Tóm lược áp dụng cho STCS)

## 1. Ý nghĩa các tín hiệu đèn điều khiển giao thông

Theo Quy chuẩn kỹ thuật quốc gia về báo hiệu đường bộ (**QCVN 41/BGTVT**):

- **Tín hiệu Xanh (`GREEN`)**: Cho phép các phương tiện đi thẳng, rẽ phải hoặc rẽ trái (trừ khi có biển cấm rẽ), nhưng phải nhường đường cho người đi bộ đang ở trong phần đường dành cho người đi bộ và các xe còn chưa thoát khỏi nút giao từ pha trước.
- **Tín hiệu Vàng (`YELLOW_CLEARANCE`)**: Báo hiệu sự thay đổi tín hiệu từ xanh sang đỏ. Khi đèn vàng bật sáng, người điều khiển phương tiện phải cho xe dừng lại trước vạch dừng (`stop line`); trường hợp đã đi quá vạch dừng hoặc đã quá gần vạch dừng nếu dừng lại sẽ nguy hiểm thì được đi tiếp. Thời gian đèn vàng tại nút giao đô thị tối thiểu là **3 giây** (với đường tốc độ ≥ 60 km/h khuyến nghị 4–5 giây).
- **Tín hiệu Đỏ (`RED` & `ALL_RED_CLEARANCE`)**: Cấm đi; các phương tiện phải dừng trước vạch dừng. Khoảng **Toàn đỏ (`ALL_RED`, ≥ 2 giây)** dùng để giải phóng mặt cắt nút giao trước khi mở hướng cắt ngang xung đột.
- **Tín hiệu Vàng nhấp nháy (`FLASHING_YELLOW`)**: Được phép đi nhưng người điều khiển phương tiện phải giảm tốc độ, chú ý quan sát và nhường đường cho người đi bộ hoặc các phương tiện khác theo quy tắc giao thông đường bộ. Thường dùng ban đêm lưu lượng rất thấp hoặc khi bộ điều khiển gặp sự cố phần cứng.

## 2. Nguyên tắc chống xung đột dòng xe (Conflict Matrix)

- Tại nút giao đồng mức 4 nhánh tiêu chuẩn, hai trục cắt nhau (**Bắc–Nam** và **Đông–Tây**) tạo thành các cặp xung đột giao cắt trực tiếp: `(NORTH, EAST)`, `(NORTH, WEST)`, `(SOUTH, EAST)`, `(SOUTH, WEST)`.
- **Quy tắc bất biến tuyệt đối**: Không bao giờ cho phép bất kỳ cặp hướng xung đột nào đồng thời mang tín hiệu mở (`GREEN` hoặc `YELLOW`). Nếu bộ kiểm tra phát hiện xung đột, hệ thống phải cưỡng bức toàn bộ nút giao về trạng thái an toàn (`ALL_RED` / `FAILSAFE`) ngay lập tức.

## 3. Quy tắc ưu tiên phương tiện khẩn cấp và phân quyền truy cập hình ảnh

- **Thứ tự xe ưu tiên**: Xe chữa cháy đi làm nhiệm vụ → Xe quân sự, xe công an đi làm nhiệm vụ khẩn cấp, đoàn xe có xe cảnh sát dẫn đường → Xe cứu thương đang thực hiện nhiệm vụ cấp cứu → Xe hộ đê, xe đi làm nhiệm vụ khắc phục sự cố thiên tai, dịch bệnh.
- Khi cấp quyền ưu tiên đèn xanh cho hướng có xe khẩn cấp, hệ thống **vẫn bắt buộc tuân thủ giai đoạn chuyển tiếp Vàng và Toàn đỏ** để không gây tai nạn cho các phương tiện đang lưu thông hợp pháp ở hướng cắt ngang.
- **Bảo vệ quyền riêng tư hình ảnh (NFR15)**: Chỉ các vai trò vận hành trực tiếp (`ADMIN`, `OPERATOR`, `MANAGER`) mới có quyền `live:view` xem luồng hình ảnh camera trực tiếp. Vai trò `VIEWER` (Người xem dữ liệu) chỉ được phép tra cứu số liệu thống kê, cảnh báo và hỏi trợ lý số liệu tổng hợp, không truy cập luồng video.
