"""Camera Stream Manager (US03): kết nối nguồn camera, đo FPS/bitrate, trạng thái kết nối, tự động kết nối lại.

Nguồn hỗ trợ:
* TRAFFICSIM — camera của app mô phỏng TrafficSim (app.vision_engine.trafficsim), YOLO chạy theo lô 4 camera.
* RTSP / HTTP / FILE — đọc bằng OpenCV trong thread riêng, suy luận YOLO, phát MJPEG đã chú thích.
"""
from __future__ import annotations

import logging
import threading
import time
from dataclasses import dataclass

from app.core.config import settings
from app.vision_engine.detector import Detection, DetectionMetrics, YoloDetector, load_detector
from app.vision_engine.trafficsim import SimCameraSource

log = logging.getLogger("stcs.stream")

ONLINE, DEGRADED, OFFLINE, CONNECTING = "ONLINE", "DEGRADED", "OFFLINE", "CONNECTING"


def opencv_available() -> bool:
    try:
        import cv2  # type: ignore  # noqa: F401

        return True
    except Exception:
        return False


@dataclass
class CameraInfo:
    id: int
    code: str
    name: str
    direction: str
    source_type: str
    stream_url: str
    resolution: str
    target_fps: int
    is_enabled: bool = True


class CameraStream:
    def __init__(self, info: CameraInfo, frame_hz: float) -> None:
        self.info = info
        self.frame_hz = frame_hz
        self.status = CONNECTING
        self.connected = False
        self.fps = 0.0
        self.frame_no = 0
        self.last_frame_at = 0.0
        self.connected_since: float | None = None
        self.reconnect_attempts = 0
        self.next_reconnect_at = 0.0
        self.error: str | None = None
        self.bitrate_kbps = 0.0
        self.latency_ms: float | None = None
        self.real: OpenCVSource | SimCameraSource | None = None
        if info.is_enabled:
            try:
                self.real = SimCameraSource(info.stream_url) if info.source_type == "TRAFFICSIM" else OpenCVSource(info)
            except ValueError as exc:
                self.error = str(exc)
        self._try_connect(time.time())

    @property
    def metrics(self) -> DetectionMetrics | None:
        return self.real.metrics if self.real is not None else None

    # ------------------------------------------------------------- connection
    def _try_connect(self, now: float) -> bool:
        if not self.info.is_enabled:
            self.connected = False
            self.error = "Camera đã bị vô hiệu hoá"
            return False
        ok = self.real is not None and self.real.start()
        if ok:
            self.connected = True
            self.connected_since = now
            self.reconnect_attempts = 0
            self.error = None
            self.last_frame_at = now
        else:
            self.error = (self.real.error if self.real else self.error) or "Nguồn không hợp lệ"
            self.connected = False
            self.reconnect_attempts += 1
            delay = min(settings.reconnect_base_s * (2 ** (self.reconnect_attempts - 1)), settings.reconnect_max_s)
            self.next_reconnect_at = now + delay
        return ok

    def force_reconnect(self) -> None:
        self.next_reconnect_at = 0.0
        if self.real is not None:
            self.real.stop()
        self.connected = False
        self._try_connect(time.time())

    def _res(self) -> tuple[int, int]:
        try:
            w, h = self.info.resolution.lower().split("x")
            return int(w), int(h)
        except ValueError:
            return 1280, 720

    # ------------------------------------------------------------- read
    def read_real(self, now: float) -> list[Detection] | None:
        src = self.real
        if src is None:
            return None
        if not src.running:
            self.connected = False
            if now >= self.next_reconnect_at:
                self._try_connect(now)
            return None
        if not self.connected:
            self._try_connect(now)
        frame_no, dets, fps = src.poll()
        if frame_no is None or frame_no == self.frame_no:
            return None
        self.frame_no = frame_no
        self.last_frame_at = now
        self.fps = fps
        if isinstance(src, SimCameraSource):
            self.bitrate_kbps, self.latency_ms, res = src.stats()
            if res:
                self.info.resolution = res
        return dets

    def evaluate(self, now: float) -> str:
        expected = min(float(self.info.target_fps), self.frame_hz)
        if not self.info.is_enabled:
            self.status = OFFLINE
        elif not self.connected or now - self.last_frame_at > settings.camera_timeout_s:
            if self.connected and now - self.last_frame_at > settings.camera_timeout_s:
                self.connected = False
                self.error = (self.real.error if self.real else None) or "Không nhận được khung hình (timeout)"
                self.next_reconnect_at = now + settings.reconnect_base_s
            elif not self.connected and self.real is not None:
                self.error = self.real.error or self.error
            self.status = OFFLINE
        elif self.frame_no > 20 and self.fps < 0.6 * expected:
            self.status = DEGRADED
        else:
            self.status = ONLINE
        if self.status == OFFLINE:
            self.fps = 0.0
            self.bitrate_kbps = 0.0
        return self.status

    def snapshot(self, now: float) -> dict:
        w, h = self._res()
        return {
            "id": self.info.id,
            "code": self.info.code,
            "name": self.info.name,
            "direction": self.info.direction,
            "source_type": self.info.source_type,
            "status": self.status,
            "fps": round(self.fps, 1),
            "target_fps": self.info.target_fps,
            "resolution": f"{w}x{h}",
            "bitrate_kbps": round(self.bitrate_kbps),
            "latency_ms": None if self.latency_ms is None else round(self.latency_ms),
            "frame_no": self.frame_no,
            "error": self.error,
            "reconnect_attempts": self.reconnect_attempts,
            "next_reconnect_in": round(max(0.0, self.next_reconnect_at - now), 1) if not self.connected else None,
            "uptime_s": round(now - self.connected_since) if self.connected and self.connected_since else 0,
        }

    def close(self) -> None:
        if self.real is not None:
            self.real.stop()


class OpenCVSource:
    """Đọc RTSP/HTTP/FILE bằng OpenCV trong thread nền, suy luận YOLO, giữ JPEG đã chú thích mới nhất cho MJPEG."""

    def __init__(self, info: CameraInfo) -> None:
        self.info = info
        self.error: str | None = None
        self.running = False
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock()
        self._frame_no = 0
        self._dets: list[Detection] = []
        self._jpeg: bytes | None = None
        self._fps = 0.0
        self._stop = threading.Event()
        self.detector: YoloDetector | None = None

    def start(self) -> bool:
        if self.running:
            return True
        if not opencv_available():
            self.error = "Chưa cài OpenCV (pip install -r requirements-vision.txt)"
            return False
        import cv2  # type: ignore

        cap = cv2.VideoCapture(self.info.stream_url)
        if not cap.isOpened():
            self.error = f"Không mở được nguồn {self.info.source_type}: {self.info.stream_url}"
            cap.release()
            return False
        if self.detector is None:
            self.detector, _ = load_detector()
        self._stop.clear()
        self.running = True
        self._thread = threading.Thread(target=self._loop, args=(cap,), daemon=True, name=f"cam-{self.info.code}")
        self._thread.start()
        return True

    def stop(self) -> None:
        self._stop.set()
        self.running = False

    def _loop(self, cap) -> None:  # pragma: no cover - cần camera thật
        import cv2  # type: ignore

        last = time.time()
        interval = 1.0 / max(self.info.target_fps, 1)
        is_file = self.info.source_type == "FILE"
        while not self._stop.is_set():
            ok, frame = cap.read()
            if not ok:
                if is_file:
                    cap.set(cv2.CAP_PROP_POS_FRAMES, 0)
                    continue
                self.error = "Mất luồng video từ camera"
                break
            dets: list[Detection] = []
            if self.detector is not None:
                try:
                    dets = self.detector.detect_frame(frame)
                except Exception as exc:
                    self.error = str(exc)
            h, w = frame.shape[:2]
            for d in dets:
                x1, y1, x2, y2 = (int(d.box[0] * w), int(d.box[1] * h), int(d.box[2] * w), int(d.box[3] * h))
                cv2.rectangle(frame, (x1, y1), (x2, y2), (16, 185, 129), 2)
                cv2.putText(frame, f"{d.cls} {d.conf:.2f}", (x1, max(12, y1 - 4)),
                            cv2.FONT_HERSHEY_SIMPLEX, 0.45, (16, 185, 129), 1)
            ok_j, buf = cv2.imencode(".jpg", frame, [int(cv2.IMWRITE_JPEG_QUALITY), 70])
            now = time.time()
            with self._lock:
                self._frame_no += 1
                self._dets = dets
                if ok_j:
                    self._jpeg = buf.tobytes()
                inst = 1.0 / max(now - last, 1e-3)
                self._fps = 0.9 * self._fps + 0.1 * inst if self._fps else inst
            last = now
            if is_file:
                time.sleep(interval)
        cap.release()
        self.running = False

    @property
    def metrics(self) -> DetectionMetrics | None:
        return self.detector.metrics if self.detector is not None else None

    def poll(self) -> tuple[int | None, list[Detection], float]:
        with self._lock:
            if self._frame_no == 0:
                return None, [], 0.0
            return self._frame_no, list(self._dets), self._fps

    def latest_jpeg(self) -> bytes | None:
        with self._lock:
            return self._jpeg

    def latest_frame(self) -> tuple[bytes | None, int]:
        return self.latest_jpeg(), 0  # ảnh luôn là khung mới nhất → hộp hiện tại
