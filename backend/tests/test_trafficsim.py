"""Kết nối TrafficSim: ánh xạ pha đèn, URL, nhận khung hình và hành vi khi app sim tắt."""
import time

import pytest

from app.control_engine.phases import Color
from app.vision_engine.trafficsim import SimCameraSource, TrafficSimSignalController, camera_url, parse_url, sim_phase
from tests.fakesim import FakeSim

G, Y, R, F = Color.GREEN, Color.YELLOW, Color.RED, Color.FLASHING_YELLOW


def heads(ns, ew):
    return {"NORTH": ns, "SOUTH": ns, "EAST": ew, "WEST": ew}


@pytest.mark.parametrize("h, want", [
    (heads(G, R), "NS_GREEN"),
    (heads(R, G), "EW_GREEN"),
    (heads(Y, R), "EW_GREEN"),   # NS đang vàng → sim chuyển sang EW (tự chèn vàng + toàn đỏ)
    (heads(R, Y), "NS_GREEN"),
    (heads(R, R), None),         # toàn đỏ: giữ nguyên lệnh trước
    (heads(F, F), "AUTO"),       # sim không có chớp vàng → trả về chu kỳ tự động
])
def test_sim_phase_mapping(h, want):
    assert sim_phase(h) == want


def test_urls():
    assert parse_url("trafficsim://127.0.0.1:9001/Cam_E") == ("127.0.0.1", 9001, "Cam_E")
    assert parse_url("trafficsim://localhost") == ("localhost", 9000, None)
    assert camera_url("trafficsim://127.0.0.1:9001", "WEST") == "trafficsim://127.0.0.1:9001/Cam_W"
    with pytest.raises(ValueError):
        parse_url("rtsp://127.0.0.1/Cam_N")


def _wait(fn, timeout=8.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if fn():
            return True
        time.sleep(0.05)
    return False


def test_frames_flow_then_sim_shutdown_means_no_data():
    sim = FakeSim()
    src = SimCameraSource(f"trafficsim://127.0.0.1:{sim.port}/Cam_N")
    ctl = TrafficSimSignalController(f"trafficsim://127.0.0.1:{sim.port}", "test")
    try:
        assert not src.start() or src.running  # lần đầu có thể chưa kịp kết nối
        assert _wait(lambda: src.running)
        frame_no, dets, _ = src.poll()
        assert frame_no and dets == [] and src.latest_jpeg()
        assert ctl.poll_heartbeat() and ctl.fault is None

        ctl.apply_state(heads(Y, R), "AUTO")
        assert _wait(lambda: {"cmd": "set_phase", "phase": "EW_GREEN"} in sim.commands)

        sim.stop()
        assert _wait(lambda: not src.running)
        assert ctl.fault == "OFFLINE" and not ctl.apply_state(heads(G, R), "AUTO").ok
        assert "TrafficSim" in (src.error or "")
    finally:
        src.stop()
        ctl.close()
        sim.stop()
