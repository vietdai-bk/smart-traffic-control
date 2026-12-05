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
from scripts.edge_agent import build_message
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
        msg = build_message(local, {}, "Cam_N", seq=7)
        remote = trafficsim.get_link("127.0.0.1", sim.port)  # phía cloud: chưa có edge → offline
        assert isinstance(remote, EdgeLink) and not remote.connected
        label = remote.label

        with client.websocket_connect("/ws/edge", headers={"Authorization": f"Bearer {TOKEN}"}) as ws:
            remote.set_target("EW_GREEN")
            ws.send_bytes(msg)
            assert json.loads(ws.receive_text()) == {"ack": 7, "sim": label, "target": "EW_GREEN"}
            assert remote.connected and remote.detector.name == local.detector.name
            f = remote.frame("Cam_N")
            assert f.jpeg == local.frame("Cam_N").jpeg and f.width == 128 and f.dets == []
            assert remote.frame("Cam_S").jpeg is None and remote.frame("Cam_S").frame_no  # ảnh chỉ của Cam_N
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
