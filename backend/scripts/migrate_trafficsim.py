"""Chuyển CSDL cũ (dữ liệu mô phỏng giả) sang TrafficSim. Chạy được nhiều lần.

    python -m scripts.migrate_trafficsim            # chỉ xem sẽ đổi gì
    python -m scripts.migrate_trafficsim --apply    # thực hiện

- Xoá toàn bộ dữ liệu lịch sử (do bộ mô phỏng cũ / seed sinh ra): thống kê, chu kỳ đèn, lệnh, cảnh báo, sự cố,
  quyết định LLM, nhật ký. KHÔNG hoàn tác được.
- Nút giao thứ i (theo id) → bộ điều khiển trafficsim://127.0.0.1:(9000+i), 2 làn mỗi hướng.
- Camera → nguồn TRAFFICSIM (Cam_N/S/E/W của app sim tương ứng), ROI & vạch đếm theo hiệu chuẩn camera sim.
Giữ nguyên tài khoản, tên nút giao, ngưỡng và thời gian đèn.
"""
from __future__ import annotations

import sys

from sqlalchemy import delete, func, select

from app.db.session import session_scope
from app.models import (
    Alert,
    AuditLog,
    DeviceIncident,
    Intersection,
    LlmDecision,
    SignalCommand,
    SignalCycle,
    TrafficStat,
)
from app.vision_engine.geometry import CameraCalibration
from app.vision_engine.trafficsim import camera_url

HISTORY = (TrafficStat, SignalCycle, SignalCommand, Alert, DeviceIncident, LlmDecision, AuditLog)
BASE_PORT = 9000
LANES = 2


def main(apply: bool) -> None:
    with session_scope() as db:
        for model in HISTORY:
            n = db.scalar(select(func.count()).select_from(model))
            print(f"{model.__tablename__:<18} {n:>8} dòng sẽ bị xoá")
            if apply:
                db.execute(delete(model))
        calib = CameraCalibration(lanes=LANES)
        for i, it in enumerate(db.scalars(select(Intersection).order_by(Intersection.id))):
            endpoint = f"trafficsim://127.0.0.1:{BASE_PORT + i}"
            print(f"Nút giao #{it.id} {it.code}: {it.controller_endpoint} → {endpoint}")
            if apply:
                it.controller_endpoint, it.controller_model, it.lanes_per_approach = endpoint, "TrafficSim (Unity)", LANES
            for cam in it.cameras:
                url = camera_url(endpoint, cam.direction)
                print(f"  {cam.code}: {cam.source_type} {cam.stream_url} → TRAFFICSIM {url}")
                if apply:
                    cam.source_type, cam.stream_url, cam.resolution, cam.target_fps = "TRAFFICSIM", url, "1280x720", 10
                    cam.roi, cam.counting_line = calib.roi_polygon(cam.roi_length_m), calib.counting_line()
        if not apply:
            db.rollback()
            print("\nChưa đổi gì. Thêm --apply để thực hiện.")
        else:
            print("\nĐã chuyển sang TrafficSim.")


if __name__ == "__main__":
    main("--apply" in sys.argv)
