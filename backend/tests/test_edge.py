"""Chế độ edge: web trên cloud nhận số liệu/ảnh do edge agent đẩy lên, lệnh đèn đi ngược lại."""
import dataclasses
import json
import time

import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from app.main import app
from app.vision_engine import trafficsim
from app.vision_engine.trafficsim import EdgeLink, SimLink
from scripts.edge_agent import CAMS, build_message
from tests.fakesim import FakeSim

TOKEN = "edge-secret"


@pytest.fixture
def edge_mode(monkeypatch):
    monkeypatch.setattr(trafficsim, "settings", dataclasses.replace(trafficsim.settings, edge_token=TOKEN))


@pytest.fixture(scope="module")
def client():
    with TestClient(app) as c:
        yield c


def _wait(fn, timeout=8.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if fn():
            return True
        time.sleep(0.05)
    return False


def test_edge_rejects_bad_token(client, edge_mode):
    for headers in ({}, {"Authorization": "Bearer sai"}):
        with pytest.raises(WebSocketDisconnect):
            with client.websocket_connect("/ws/edge", headers=headers) as ws:
                ws.receive_text()


def test_edge_roundtrip(client, edge_mode):
    sim = FakeSim()
    local = SimLink("127.0.0.1", sim.port)  # phía máy chạy sim
    local.acquire()
    try:
        assert _wait(lambda: local.connected and all(local.frame(c) for c in ("Cam_N", "Cam_S", "Cam_E", "Cam_W")))
        msg = build_message(local, {}, CAMS, seq=7)
        remote = trafficsim.get_link("127.0.0.1", sim.port)  # phía cloud: chưa có edge → offline
        assert isinstance(remote, EdgeLink) and not remote.connected
        label = remote.label

        with client.websocket_connect("/ws/edge", headers={"Authorization": f"Bearer {TOKEN}"}) as ws:
            remote.set_target("EW_GREEN")
            ws.send_bytes(msg)
            assert json.loads(ws.receive_text()) == {"ack": 7, "sim": label, "target": "EW_GREEN", "want": []}
            assert remote.connected and remote.detector.name == local.detector.name
            for cam in ("Cam_N", "Cam_S", "Cam_E", "Cam_W"):  # cả bộ 4 ảnh, đúng camera nào ảnh nấy
                f = remote.frame(cam)
                assert f.jpeg and f.jpeg == local.frame(cam).jpeg and f.width == 128 and f.dets == []
            with trafficsim.SimCameraSource(f"trafficsim://127.0.0.1:{sim.port}/Cam_E").viewing():
                ws.send_bytes(msg)  # web đang mở luồng Cam_E → edge chỉ cần gửi ảnh Cam_E
                assert json.loads(ws.receive_text())["want"] == ["Cam_E"]
            assert remote.watched() == []  # đóng luồng → không gửi ảnh nữa
        assert _wait(lambda: not remote.connected)  # edge ngắt → camera OFFLINE, không còn số liệu
        assert remote.take_target() == "EW_GREEN"  # edge nối lại sẽ nhận lại lệnh đèn
    finally:
        local.release()
        sim.stop()


def test_edge_rejects_unlisted_host(client, edge_mode):
    head = json.dumps({"sim": "10.0.0.9:9000", "connected": True, "frames": []}).encode()
    with client.websocket_connect("/ws/edge", headers={"Authorization": f"Bearer {TOKEN}"}) as ws:
        ws.send_bytes(len(head).to_bytes(4, "big") + head)
        with pytest.raises(WebSocketDisconnect):
            ws.receive_text()


def test_overlay_uses_tracks_of_shown_jpeg():
    """Qua edge ảnh về thưa hơn số liệu: hộp gửi lên web phải là của khung đang hiện trong ảnh, không phải khung mới nhất."""
    from collections import deque
    from app.services.runtime import DirectionPipeline

    p = DirectionPipeline.__new__(DirectionPipeline)
    p.tracks, p.track_hist = [], deque([(3, [["f3"]]), (5, [["f5"]]), (6, [["f6"]])])
    assert p.shown_rows(5) == [["f5"]]
    assert p.shown_rows(4) == [["f3"]]  # khung ảnh bị bỏ qua khi tracker poll → lấy khung gần nhất trước đó
    assert p.shown_rows(0) == []  # camera RTSP thường: ảnh luôn mới → track hiện tại


def test_overlay_draws_raw_yolo_box_of_frame():
    """Hộp vẽ trên ảnh là hộp YOLO thô của khung đó (hộp làm mượt đi sau xe đang chạy)."""
    from app.services.runtime import DirectionPipeline
    from app.vision_engine.detector import Detection
    from app.vision_engine.geometry import CameraCalibration
    from app.vision_engine.tracker import CentroidTracker

    tr = CentroidTracker(CameraCalibration(lanes=2))
    for x in (0.10, 0.12, 0.14):  # xe chạy sang phải
        tracks = tr.update([Detection((x, 0.5, x + 0.1, 0.6), "car", 0.9)], 0.1)
    rows = DirectionPipeline._rows(tracks)
    assert len(rows) == 1 and rows[0][1:5] == [0.14, 0.5, 0.24, 0.6]
    assert tracks[0].box[0] < 0.14  # hộp làm mượt vẫn giữ cho đếm/tốc độ
    tracks = tr.update([], 0.1)  # khung này không thấy xe: còn track (coasting) nhưng không vẽ
    assert tracks and DirectionPipeline._rows(tracks) == []
