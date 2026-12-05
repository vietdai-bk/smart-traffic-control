import os
import tempfile

_tmp = tempfile.mkdtemp(prefix="stcs-test-")
# STCS_TEST_DATABASE_URL: chạy cả bộ test trên Postgres (vd. Supabase/Docker); mặc định SQLite tạm
os.environ["STCS_DATABASE_URL"] = os.environ.get("STCS_TEST_DATABASE_URL", f"sqlite:///{_tmp}/test.db")
os.environ["STCS_SEED"] = "1"
os.environ["STCS_FRONTEND_DIST"] = os.path.join(_tmp, "no-dist")
os.environ["STCS_NO_DOTENV"] = "1"
os.environ["STCS_DEMO_MODE"] = "1"  # test đăng nhập bằng mật khẩu mẫu
os.environ["STCS_JWT_SECRET_FILE"] = os.path.join(_tmp, ".jwt_secret")

import socket  # noqa: E402

from tests.fakesim import FakeDetector, FakeSim  # noqa: E402


def _start_fake_sim() -> tuple[FakeSim, socket.socket]:
    """Nút giao 1 → sim giả ở cổng P; nút giao 2 → cổng P+1 được giữ chỗ nhưng không nghe (như sim chưa chạy).
    Không dùng 9000: app TrafficSim thật có thể đang chạy ở đó."""
    while True:
        sim = FakeSim()
        hold = socket.socket()
        try:
            hold.bind(("127.0.0.1", sim.port + 1))
            return sim, hold
        except OSError:
            hold.close()
            sim.stop()


FAKE_SIM, _HOLD = _start_fake_sim()
os.environ["STCS_TRAFFICSIM_BASE_PORT"] = str(FAKE_SIM.port)

import app.vision_engine.detector as _det  # noqa: E402

_det._detector = FakeDetector()  # không nạp YOLO thật trong test

import pytest  # noqa: E402


@pytest.fixture(autouse=True)
def _reset_login_guard():
    """Mọi request trong TestClient dùng chung một IP — xoá bộ đếm sai giữa các test."""
    from app.core.login_guard import login_guard

    login_guard.reset()
    yield
