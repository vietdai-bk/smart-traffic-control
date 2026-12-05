"""TrafficSim giả cho test: nói đúng giao thức TCP của app Unity (độ dài uint32 big-endian + JSON / JPEG)."""
import json
import socket
import struct
import threading

import cv2
import numpy as np

_JPEG = cv2.imencode(".jpg", np.full((72, 128, 3), 90, np.uint8))[1].tobytes()


class FakeSim:
    def __init__(self, port: int = 0) -> None:
        self.cameras = ["Cam_N", "Cam_S", "Cam_E", "Cam_W"]
        self.commands: list[dict] = []
        self.phase = "NS_GREEN"
        self._srv = socket.create_server(("127.0.0.1", port))
        self.port = self._srv.getsockname()[1]
        self._conns: list[socket.socket] = []
        self._running = True
        threading.Thread(target=self._accept, daemon=True).start()

    def stop(self) -> None:
        """Như tắt app sim: đóng cổng và mọi kết nối."""
        self._running = False
        self._srv.close()
        for c in self._conns:
            try:
                c.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            c.close()

    def _accept(self) -> None:
        while self._running:
            try:
                conn, _ = self._srv.accept()
            except OSError:
                return
            self._conns.append(conn)
            threading.Thread(target=self._serve, args=(conn,), daemon=True).start()

    @staticmethod
    def _send(conn, data: bytes) -> None:
        conn.sendall(struct.pack(">I", len(data)) + data)

    @staticmethod
    def _recv(conn) -> bytes:
        def exact(n):
            buf = b""
            while len(buf) < n:
                chunk = conn.recv(n - len(buf))
                if not chunk:
                    raise ConnectionError
                buf += chunk
            return buf

        (n,) = struct.unpack(">I", exact(4))
        return exact(n)

    def _serve(self, conn) -> None:
        try:
            while True:
                req = json.loads(self._recv(conn))
                cmd = req.get("cmd")
                if cmd == "get_frames":
                    cams = list(self.cameras)
                    header = {"ok": True, "frames": [{"camera": c, "width": 128, "height": 72} for c in cams],
                              "state": {"phase": self.phase, "mode": "external", "sim_time": 1.0}}
                    self._send(conn, json.dumps(header).encode())
                    for _ in cams:
                        self._send(conn, _JPEG)
                    continue
                self.commands.append(req)
                if cmd == "set_phase":
                    self.phase = req["phase"]
                self._send(conn, b'{"ok": true}')
        except (ConnectionError, OSError, ValueError):
            conn.close()


class FakeDetector:
    """Thay YOLO trong test: không phát hiện gì, nhưng chạy đúng đường đi của detector thật."""

    name = "FakeYOLO"

    def __init__(self) -> None:
        from app.vision_engine.detector import DetectionMetrics

        self.metrics = DetectionMetrics()

    def detect_frames(self, frames):
        self.metrics.record(1.0, 0, 0, 0, None, 0)
        return [[] for _ in frames]
