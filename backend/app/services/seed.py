"""Khởi tạo CSDL trống: tài khoản, nút giao và camera trỏ vào TrafficSim (nút 1: cổng 9000, nút 2: cổng 9001).

Không tạo dữ liệu lịch sử: thống kê, chu kỳ đèn, cảnh báo, sự cố chỉ đến từ luồng camera thật của TrafficSim.
"""
from __future__ import annotations

import logging
import os
import secrets
from datetime import datetime, timezone

from sqlalchemy.orm import Session

from app.core.config import BASE_DIR, settings
from app.core.rbac import Role
from app.core.security import hash_password, verify_password
from app.models import Camera, Intersection, User
from app.vision_engine.geometry import CameraCalibration
from app.vision_engine.trafficsim import camera_url

log = logging.getLogger("stcs.seed")
DIRS = ("NORTH", "SOUTH", "EAST", "WEST")
DIR_VI = {"NORTH": "Bắc", "SOUTH": "Nam", "EAST": "Đông", "WEST": "Tây"}

USERS = [
    ("admin", "admin123", "Thái Viết Đại", Role.ADMIN, "admin@stcs.danang.gov.vn", True),
    ("operator", "operator123", "Đoàn Thanh Tuyển", Role.OPERATOR, "operator@stcs.danang.gov.vn", True),
    ("manager", "manager123", "Nguyễn Thị Hà Tiên", Role.MANAGER, "manager@stcs.danang.gov.vn", True),
]

# Nút giao thứ i dùng app TrafficSim ở cổng SIM_BASE_PORT + i (chạy thêm: ./run_sim.sh -port 9001)
SIM_BASE_PORT = int(os.environ.get("STCS_TRAFFICSIM_BASE_PORT", "9000"))

INTERSECTIONS = [
    dict(
        code="DN-DBP-NTP", name="Nút giao Điện Biên Phủ – Nguyễn Tri Phương", district="Thanh Khê, Đà Nẵng",
        description="Nút giao 4 nhánh có lưu lượng cao vào giờ cao điểm sáng/chiều, trục Điện Biên Phủ là trục chính.",
        latitude=16.06654, longitude=108.20012, ns_road="Nguyễn Tri Phương", ew_road="Điện Biên Phủ",
        lanes_per_approach=2, fixed_green_ns=30, fixed_green_ew=30,
        controller_endpoint=f"trafficsim://127.0.0.1:{SIM_BASE_PORT}", controller_model="TrafficSim (Unity)",
        density_medium=40, density_high=70, cycle_min_s=50,
    ),
    dict(
        code="DN-CR-BD", name="Nút giao Cầu Rồng – Bạch Đằng", district="Hải Châu, Đà Nẵng",
        description="Nút giao đầu cầu Rồng, lưu lượng du lịch lớn buổi tối và cuối tuần; trục Bạch Đằng ven sông Hàn.",
        latitude=16.06128, longitude=108.22462, ns_road="Bạch Đằng", ew_road="Nguyễn Văn Linh – Cầu Rồng",
        lanes_per_approach=2, fixed_green_ns=35, fixed_green_ew=35,
        controller_endpoint=f"trafficsim://127.0.0.1:{SIM_BASE_PORT + 1}", controller_model="TrafficSim (Unity)",
        density_medium=38, density_high=68, cycle_min_s=50,
    ),
]

def credentials_file() -> str:
    return os.environ.get("STCS_INITIAL_CREDENTIALS_FILE", str(BASE_DIR / "data" / "initial_credentials.txt"))


def _initial_password(demo_pw: str, username: str, generated: list[tuple[str, str]]) -> str:
    """Chế độ demo: mật khẩu mẫu công khai. Ngoài demo: mật khẩu ngẫu nhiên, ghi lại để báo cho quản trị viên."""
    if settings.demo_mode:
        return demo_pw
    # Host không có shell/ổ đĩa bền (vd. Render Free) không đọc được file mật khẩu → cho đặt qua biến môi trường
    env_pw = os.environ.get(f"STCS_INITIAL_PASSWORD_{username.upper()}", "")
    if len(env_pw) >= 8:
        return env_pw
    pw = secrets.token_urlsafe(12)
    generated.append((username, pw))
    return pw


def _write_credentials(generated: list[tuple[str, str]]) -> None:
    """Ghi mật khẩu khởi tạo vào file quyền 600 (không in mật khẩu ra log)."""
    if not generated:
        return
    path = credentials_file()
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    with os.fdopen(fd, "a", encoding="utf-8") as fh:
        fh.write(f"# Mật khẩu khởi tạo STCS — {datetime.now(timezone.utc):%Y-%m-%d %H:%M} UTC. "
                 "Đăng nhập, đổi mật khẩu, rồi xoá file này.\n")
        for username, pw in generated:
            fh.write(f"{username}\t{pw}\n")
    log.warning("Đã tạo %d tài khoản với mật khẩu ngẫu nhiên — xem %s rồi xoá file sau khi đổi mật khẩu",
                len(generated), path)


def warn_demo_passwords(db: Session) -> list[str]:
    """Ngoài chế độ demo: cảnh báo tài khoản đang hoạt động vẫn dùng mật khẩu mẫu công khai."""
    if settings.demo_mode:
        return []
    weak = []
    for username, pw, *_ in USERS:
        u = db.query(User).filter(User.username == username).first()
        if u and u.is_active and verify_password(pw, u.password_hash):
            weak.append(username)
    if weak:
        log.warning("Tài khoản vẫn dùng mật khẩu mẫu công khai: %s — đổi ngay (STCS_DEMO_MODE=0)", ", ".join(weak))
    return weak


def seed_if_empty(db: Session) -> bool:
    # Không tự tạo lại tài khoản mẫu trên CSDL đã có dữ liệu: tài khoản đã bị Quản trị viên xoá phải mất hẳn
    if db.query(User).count() > 0:
        warn_demo_passwords(db)
        return False
    log.info("Khởi tạo tài khoản, nút giao và camera…")
    now = datetime.now(timezone.utc)

    users = []
    generated: list[tuple[str, str]] = []
    for username, pw, full, role, email, active in USERS:
        u = User(username=username, full_name=full, role=role.value, email=email,
                 password_hash=hash_password(_initial_password(pw, username, generated)),
                 is_active=active, created_at=now)
        db.add(u)
        users.append(u)

    inters = []
    for spec in INTERSECTIONS:
        it = Intersection(**spec, created_at=now)
        db.add(it)
        db.flush()
        calib = CameraCalibration(lanes=it.lanes_per_approach)
        short = it.code.split("-", 1)[1]
        for d in DIRS:
            db.add(Camera(
                code=f"CAM-{short}-{d[0]}", name=f"Camera hướng {DIR_VI[d]} — {it.ns_road if d in ('NORTH', 'SOUTH') else it.ew_road}",
                intersection_id=it.id, direction=d, source_type="TRAFFICSIM",
                stream_url=camera_url(it.controller_endpoint, d), resolution="1280x720",
                target_fps=10, roi=calib.roi_polygon(60.0), counting_line=calib.counting_line(), roi_length_m=60.0,
            ))
        inters.append(it)
    db.flush()

    db.commit()
    _write_credentials(generated)
    log.info("Đã khởi tạo cấu hình ban đầu (không có dữ liệu lịch sử — số liệu đến từ TrafficSim)")
    return True
