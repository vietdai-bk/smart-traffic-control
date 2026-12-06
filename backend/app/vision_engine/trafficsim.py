"""Kết nối TrafficSim (app Unity mô phỏng nút giao, ~/traffic_sim): camera thật + đèn tín hiệu thật của mô phỏng.

Mỗi app sim (host:port) có một `SimLink`: một kết nối TCP và một thread nền. Mỗi lượt thread lấy khung hình cả 4
camera (`get_frames`), chạy YOLO một lô, giữ kết quả + JPEG thu nhỏ cho MJPEG, rồi gửi lệnh đèn nếu có thay đổi.
Runtime (vòng 10 Hz) chỉ đọc kết quả mới nhất, không bao giờ chờ mạng.

Sim chưa chạy → `connected=False`: camera OFFLINE, không có số liệu, bộ điều khiển đèn mất kết nối.

Chế độ edge (STCS_EDGE_TOKEN, web trên cloud): server dùng `EdgeLink` — cùng giao diện nhưng dữ liệu do edge agent ở
máy chạy sim đẩy lên qua WebSocket /ws/edge (scripts/edge_agent.py); lệnh đèn đi ngược lại trên cùng kết nối.

URL: trafficsim://127.0.0.1:9000/Cam_N (camera) và trafficsim://127.0.0.1:9000 (bộ điều khiển đèn).
Giao thức: 4 byte độ dài (uint32 big-endian) + payload; lệnh là JSON; get_frames trả header JSON rồi N ảnh JPEG.
"""
from __future__ import annotations

import hmac
import json
import logging
import socket
import struct
import threading
import time
from collections import Counter
from contextlib import contextmanager
from dataclasses import dataclass, field
from urllib.parse import urlsplit

from app.control_engine.adapter import Ack, TrafficSignalControllerAdapter
from app.core.config import settings
from app.control_engine.phases import Color
from app.vision_engine.detector import Detection, DetectionMetrics, load_detector

log = logging.getLogger("stcs.trafficsim")

FRAME_HZ = 10.0          # trần số lượt lấy ảnh mỗi giây
STALE_S = 3.0            # quá thời gian này không có ảnh mới → coi như mất luồng
CONNECT_TIMEOUT_S = 2.0
IO_TIMEOUT_S = 10.0      # lượt đầu sim phải biên dịch shader nên có thể chậm vài giây
WEB_SIZE = (960, 540)    # kích thước ảnh MJPEG gửi lên web
WEB_QUALITY = 70         # chất lượng JPEG của ảnh đó
DEFAULT_PORT = 9000


def parse_url(url: str) -> tuple[str, int, str | None]:
    """trafficsim://host:port/Cam_N → (host, port, "Cam_N"); không có camera → None."""
    u = urlsplit((url or "").strip())
    if u.scheme != "trafficsim" or not u.hostname:
        raise ValueError("URL TrafficSim phải có dạng trafficsim://host:port/Cam_N")
    cam = u.path.strip("/") or None
    return u.hostname, u.port or DEFAULT_PORT, cam


SIM_CAMERAS = {"NORTH": "Cam_N", "SOUTH": "Cam_S", "EAST": "Cam_E", "WEST": "Cam_W"}


def camera_url(endpoint: str, direction: str) -> str:
    """Camera của sim cho một hướng, cùng app sim với bộ điều khiển đèn `endpoint`."""
    host, port, _ = parse_url(endpoint)
    return f"trafficsim://{host}:{port}/{SIM_CAMERAS[direction]}"


@dataclass
class CamFrame:
    frame_no: int = 0
    dets: list[Detection] = field(default_factory=list)
    jpeg: bytes | None = None
    fps: float = 0.0
    kbps: float = 0.0
    width: int = 0
    height: int = 0
    at: float = 0.0
    jpeg_no: int = 0  # frame_no của khung đang nằm trong `jpeg` (qua edge ảnh về thưa hơn số liệu)


class SimLink:
    def __init__(self, host: str, port: int) -> None:
        self.host, self.port = host, port
        self.connected = False
        self.error: str | None = "Đang kết nối TrafficSim…"
        self.rtt_ms: float | None = None
        self.last_ok_at = 0.0
        self.state: dict = {}
        self.detector = None
        self.detector_error: str | None = None
        self.vision_error: str | None = None  # lỗi khi chạy YOLO trên khung hình
        self._frames: dict[str, CamFrame] = {}
        self._viewers: Counter[str] = Counter()  # camera → số luồng MJPEG đang mở (để edge chỉ gửi ảnh cần xem)
        self._lock = threading.Lock()
        self._target: str | None = None       # "NS_GREEN" | "EW_GREEN" | "AUTO"
        self._target_dirty = False
        self._users = 0
        self._wake = threading.Event()  # đánh thức thread khi không còn ai dùng
        self._thread: threading.Thread | None = None
        self._sock: socket.socket | None = None

    @property
    def label(self) -> str:
        return f"{self.host}:{self.port}"

    # ------------------------------------------------------------------ vòng đời
    def acquire(self) -> None:
        with self._lock:
            self._users += 1
            self._wake.clear()
            if self._thread is None:  # thread chỉ tự gỡ mình (đặt None) khi đang giữ khoá và _users == 0
                self._thread = threading.Thread(target=self._loop, daemon=True, name=f"trafficsim-{self.label}")
                self._thread.start()

    def release(self) -> None:
        with self._lock:
            self._users = max(0, self._users - 1)
            if self._users == 0:
                self._wake.set()

    @property
    def _active(self) -> bool:
        return self._users > 0

    # ------------------------------------------------------------------ đọc (từ runtime)
    def frame(self, camera: str) -> CamFrame | None:
        with self._lock:
            f = self._frames.get(camera)
            return None if f is None else CamFrame(f.frame_no, list(f.dets), f.jpeg, f.fps, f.kbps, f.width,
                                                    f.height, f.at, f.jpeg_no)

    def has_camera(self, camera: str) -> bool:
        with self._lock:
            return camera in self._frames

    def metrics(self) -> DetectionMetrics | None:
        return self.detector.metrics if self.detector is not None else None

    # ------------------------------------------------------------------ đèn
    def set_target(self, target: str) -> None:
        """Pha xanh mong muốn (sim tự chèn vàng + toàn đỏ) hoặc "AUTO" (sim tự chạy chu kỳ cố định)."""
        with self._lock:
            if target != self._target:
                self._target = target
                self._target_dirty = True

    # ------------------------------------------------------------------ thread nền
    def _loop(self) -> None:
        backoff = 1.0
        while True:
            with self._lock:
                if self._users == 0:
                    self._thread = None
                    self._wake.clear()
                    return
            try:
                self._sock = socket.create_connection((self.host, self.port), timeout=CONNECT_TIMEOUT_S)
                self._sock.settimeout(IO_TIMEOUT_S)
                self._sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                self._request({"cmd": "ping"})
                log.info("Đã kết nối TrafficSim %s", self.label)
                with self._lock:
                    self._target_dirty = self._target is not None  # sim có thể vừa khởi động lại
                self.connected, self.error, backoff = True, None, 1.0
                if self.detector is None and self.detector_error is None:
                    self.detector, self.detector_error = load_detector()
                self._run()
            except (OSError, ConnectionError, ValueError, RuntimeError) as exc:
                was = self.connected
                self.connected = False
                self.error = (f"Không kết nối được TrafficSim tại {self.label} — app mô phỏng chưa chạy?"
                              if isinstance(exc, ConnectionRefusedError) else f"TrafficSim {self.label}: {exc}")
                if was:
                    log.warning("Mất kết nối TrafficSim %s: %s", self.label, exc)
            finally:
                self.connected = False
                if self._sock is not None:
                    self._sock.close()
                    self._sock = None
            self._wake.wait(backoff)
            backoff = min(backoff * 2, 8.0)

    def _run(self) -> None:
        import cv2  # type: ignore
        import numpy as np

        period = 1.0 / FRAME_HZ
        while self._active:
            t0 = time.time()
            with self._lock:
                target, dirty = self._target, self._target_dirty
                self._target_dirty = False
            if dirty and target:
                if target == "AUTO":
                    self._request({"cmd": "set_mode", "mode": "auto"})
                else:
                    self._request({"cmd": "set_phase", "phase": target})

            header = self._request({"cmd": "get_frames", "quality": 80, "state": True})
            blobs = [self._recv() for _ in header.get("frames", [])]
            now = time.time()
            self.rtt_ms = (now - t0) * 1000.0
            self.last_ok_at = now
            self.state = header.get("state") or {}

            metas = header.get("frames", [])
            imgs = [cv2.imdecode(np.frombuffer(b, np.uint8), cv2.IMREAD_COLOR) for b in blobs]
            ok = [i for i, im in enumerate(imgs) if im is not None]
            dets: dict[int, list[Detection]] = {i: [] for i in ok}
            if self.detector is not None and ok:
                try:
                    for i, d in zip(ok, self.detector.detect_frames([imgs[i] for i in ok])):
                        dets[i] = d
                    self.vision_error = None
                except Exception as exc:  # pragma: no cover - lỗi suy luận phụ thuộc môi trường
                    self.vision_error = f"Lỗi suy luận YOLO: {exc}"
                    log.exception("YOLO lỗi")
            for i in ok:
                self._store(metas[i]["camera"], imgs[i], dets[i], len(blobs[i]), now, cv2)

            self._wake.wait(max(0.0, period - (time.time() - t0)))

    def _store(self, cam: str, img, dets: list[Detection], nbytes: int, now: float, cv2) -> None:
        h, w = img.shape[:2]
        view = cv2.resize(img, WEB_SIZE)  # hộp/track do frontend vẽ đè lên (bật/tắt được)
        ok, buf = cv2.imencode(".jpg", view, [int(cv2.IMWRITE_JPEG_QUALITY), WEB_QUALITY])
        with self._lock:
            f = self._frames.setdefault(cam, CamFrame())
            if f.at:
                inst = 1.0 / max(now - f.at, 1e-3)
                f.fps = 0.8 * f.fps + 0.2 * inst if f.fps else inst
            f.kbps = nbytes * 8 / 1000.0 * max(f.fps, 0.1)
            f.frame_no += 1
            f.dets = dets
            if ok:
                f.jpeg, f.jpeg_no = buf.tobytes(), f.frame_no
            f.width, f.height, f.at = w, h, now

    # ------------------------------------------------------------------ giao thức
    def _send(self, obj: dict) -> None:
        data = json.dumps(obj).encode()
        self._sock.sendall(struct.pack(">I", len(data)) + data)

    def _exact(self, n: int) -> bytes:
        buf = bytearray()
        while len(buf) < n:
            chunk = self._sock.recv(n - len(buf))
            if not chunk:
                raise ConnectionError("sim đã đóng kết nối")
            buf += chunk
        return bytes(buf)

    def _recv(self) -> bytes:
        (n,) = struct.unpack(">I", self._exact(4))
        return self._exact(n)

    def _request(self, obj: dict) -> dict:
        self._send(obj)
        msg = json.loads(self._recv())
        if not msg.get("ok", False):
            raise RuntimeError(msg.get("error", "lỗi không rõ"))
        return msg


class _EdgeMetrics:
    """Chỉ số YOLO do edge agent tính sẵn (cùng `summary()` với DetectionMetrics)."""

    def __init__(self) -> None:
        self.data: dict = {}

    def summary(self) -> dict:
        return dict(self.data)


class _EdgeDetector:
    def __init__(self, name: str) -> None:
        self.name, self.metrics = name, _EdgeMetrics()


class EdgeLink(SimLink):
    """Sim ở máy khác (sau NAT): không tự kết nối, chỉ nhận kết quả edge agent đẩy lên qua /ws/edge."""

    def __init__(self, host: str, port: int) -> None:
        self._up = False
        super().__init__(host, port)
        self.error = f"Chưa có edge agent đẩy dữ liệu TrafficSim {self.label} lên — chạy scripts/edge_agent.py ở máy chạy sim"

    @property
    def connected(self) -> bool:  # type: ignore[override]
        return self._up and time.time() - self.last_ok_at < STALE_S

    @connected.setter
    def connected(self, value: bool) -> None:
        self._up = value

    def acquire(self) -> None:
        with self._lock:
            self._users += 1

    def release(self) -> None:
        with self._lock:
            self._users = max(0, self._users - 1)

    def ingest(self, msg: dict, blob: bytes) -> None:
        """Một lượt từ edge: trạng thái sim + khung mới của từng camera (JPEG nối liền trong `blob`)."""
        now = time.time()
        self.rtt_ms, self.state = msg.get("rtt_ms"), msg.get("state") or {}
        self.error, self.detector_error, self.vision_error = msg.get("error"), msg.get("detector_error"), msg.get("vision_error")
        model = msg.get("model")
        if not model:
            self.detector = None
        elif self.detector is None or self.detector.name != model:
            self.detector = _EdgeDetector(model)
        if self.detector is not None:
            self.detector.metrics.data = msg.get("metrics") or {}
        off = 0
        with self._lock:
            for f in msg.get("frames", []):
                cf = self._frames.setdefault(str(f["camera"]), CamFrame())
                cf.frame_no, cf.fps, cf.kbps = int(f["frame_no"]), float(f["fps"]), float(f["kbps"])
                cf.width, cf.height, cf.at = int(f["width"]), int(f["height"]), now
                cf.dets = [Detection((d[0], d[1], d[2], d[3]), str(d[4]), float(d[5])) for d in f["dets"]]
                n = int(f.get("jpeg_len", 0))
                if n:
                    cf.jpeg, cf.jpeg_no, off = blob[off:off + n], cf.frame_no, off + n
        if msg.get("connected"):
            self.last_ok_at = now
        self._up = bool(msg.get("connected"))

    def watched(self) -> list[str]:
        """Camera đang có người xem trên web: edge chỉ cần đẩy ảnh của các camera này."""
        with self._lock:
            return sorted(c for c, n in self._viewers.items() if n > 0)

    def take_target(self) -> str | None:
        """Lệnh đèn cần gửi xuống edge (chỉ khi thay đổi hoặc edge vừa kết nối lại)."""
        with self._lock:
            if not self._target_dirty:
                return None
            self._target_dirty = False
            return self._target

    def edge_gone(self) -> None:
        self._up = False
        self.error = f"Edge agent của TrafficSim {self.label} đã ngắt kết nối"
        with self._lock:
            self._target_dirty = self._target is not None  # edge kết nối lại → gửi lại lệnh đèn


_links: dict[tuple[str, int], SimLink] = {}
_links_lock = threading.Lock()


def get_link(host: str, port: int) -> SimLink:
    with _links_lock:
        link = _links.get((host, port))
        if link is None:
            link = _links[(host, port)] = (EdgeLink if settings.edge_token else SimLink)(host, port)
        return link


def edge_authorized(header: str | None) -> bool:
    token = settings.edge_token
    return bool(token) and hmac.compare_digest((header or "").encode(), f"Bearer {token}".encode())


def edge_link(label: str) -> EdgeLink | None:
    """"127.0.0.1:9000" do edge gửi lên → EdgeLink của nút giao dùng sim đó (host phải nằm trong danh sách cho phép)."""
    try:
        host, port, _ = parse_url(f"trafficsim://{label}")
    except ValueError:
        return None
    if host not in settings.trafficsim_hosts:
        return None
    link = get_link(host, port)
    return link if isinstance(link, EdgeLink) else None


class SimCameraSource:
    """Một camera của sim, cùng giao diện với OpenCVSource (start/stop/running/poll/latest_jpeg)."""

    def __init__(self, url: str) -> None:
        host, port, cam = parse_url(url)
        if not cam:
            raise ValueError("URL camera TrafficSim phải có tên camera, ví dụ trafficsim://127.0.0.1:9000/Cam_N")
        self.link = get_link(host, port)
        self.camera = cam
        self._acquired = False

    @property
    def error(self) -> str | None:
        if not self.link.connected:
            return self.link.error
        if not self.link.has_camera(self.camera):
            return f"TrafficSim {self.link.label} không có camera {self.camera}"
        return None

    @property
    def running(self) -> bool:
        f = self.link.frame(self.camera) if self.link.connected else None
        return f is not None and time.time() - f.at < STALE_S

    @property
    def metrics(self) -> DetectionMetrics | None:
        return self.link.metrics()

    def start(self) -> bool:
        if not self._acquired:
            self.link.acquire()
            self._acquired = True
        return self.running

    def stop(self) -> None:
        if self._acquired:
            self.link.release()
            self._acquired = False

    def poll(self) -> tuple[int | None, list[Detection], float]:
        f = self.link.frame(self.camera)
        if f is None or f.frame_no == 0:
            return None, [], 0.0
        return f.frame_no, f.dets, f.fps

    def latest_jpeg(self) -> bytes | None:
        f = self.link.frame(self.camera)
        return f.jpeg if f else None

    @contextmanager
    def viewing(self):
        """Trong lúc một luồng MJPEG của camera này đang mở."""
        with self.link._lock:
            self.link._viewers[self.camera] += 1
        try:
            yield
        finally:
            with self.link._lock:
                self.link._viewers[self.camera] -= 1

    def latest_frame(self) -> tuple[bytes | None, int]:
        """(JPEG, frame_no của khung trong ảnh) lấy cùng lúc, để gửi kèm đúng hộp của khung đó."""
        f = self.link.frame(self.camera)
        return (f.jpeg, f.jpeg_no) if f else (None, 0)

    def stats(self) -> tuple[float, float | None, str | None]:
        """(kbps, rtt_ms, "WxH") đo thật từ luồng sim."""
        f = self.link.frame(self.camera)
        if f is None:
            return 0.0, self.link.rtt_ms, None
        return f.kbps, self.link.rtt_ms, f"{f.width}x{f.height}" if f.width else None


def sim_phase(heads: dict[str, Color]) -> str | None:
    """Trạng thái đèn của FSM → pha xanh cần đặt cho sim. Vàng = đang chuyển sang trục kia (sim tự chèn vàng +
    toàn đỏ), toàn đỏ = giữ nguyên, chớp vàng = trả sim về chu kỳ tự động (sim không có chế độ chớp vàng)."""
    ns, ew = heads.get("NORTH"), heads.get("EAST")
    if ns == Color.FLASHING_YELLOW or ew == Color.FLASHING_YELLOW:
        return "AUTO"
    if ns == Color.GREEN:
        return "NS_GREEN"
    if ew == Color.GREEN:
        return "EW_GREEN"
    if ns == Color.YELLOW:
        return "EW_GREEN"
    if ew == Color.YELLOW:
        return "NS_GREEN"
    return None


class TrafficSimSignalController(TrafficSignalControllerAdapter):
    """Bộ điều khiển đèn = đèn trong TrafficSim (chế độ external). ACK = sim còn kết nối; độ trễ = RTT đo thật."""

    def __init__(self, endpoint: str, model: str) -> None:
        super().__init__(endpoint, model)
        host, port, _ = parse_url(endpoint)
        self.link = get_link(host, port)
        self.link.acquire()
        self._seq = 0

    @property
    def fault(self) -> str | None:
        return None if self.link.connected else "OFFLINE"

    def _ack(self) -> Ack:
        self._seq += 1
        ok = self.link.connected
        self.last_ack = Ack(ok, self._seq, self.link.rtt_ms or 0.0,
                            None if ok else self.link.error or "Mất kết nối TrafficSim")
        return self.last_ack

    def apply_state(self, heads: dict[str, Color], mode: str) -> Ack:
        target = sim_phase(heads)
        if target:
            self.link.set_target(target)
        ack = self._ack()
        self.consecutive_failures = 0 if ack.ok else self.consecutive_failures + 1
        return ack

    def poll_heartbeat(self) -> bool:
        if self.link.connected and self.link.last_ok_at > self.last_heartbeat_at:
            self.last_heartbeat_at = self.link.last_ok_at
        return self.link.connected

    def ping(self) -> Ack:
        return self._ack()

    def close(self) -> None:
        self.link.release()
