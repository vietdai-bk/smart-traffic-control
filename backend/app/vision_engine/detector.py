"""Vehicle Detector (US05): suy luận YOLO thật (ultralytics) trên khung hình camera.

Một model dùng chung cho mọi camera (`load_detector`), chạy theo lô để 4 camera của một nút giao chỉ tốn một lượt GPU.
"""
from __future__ import annotations

import logging
import threading
import time
from collections import deque
from dataclasses import dataclass
from pathlib import Path

from app.core.config import settings

log = logging.getLogger("stcs.detector")

CLASSES = ("car", "motorbike", "bus", "truck")
CONF_THRESHOLD = 0.35

@dataclass
class Detection:
    box: tuple[float, float, float, float]
    cls: str
    conf: float
    gt_id: int | None = None


class VisionAlgorithmError(RuntimeError):
    pass


def iou(a: tuple[float, float, float, float], b: tuple[float, float, float, float]) -> float:
    ix1, iy1 = max(a[0], b[0]), max(a[1], b[1])
    ix2, iy2 = min(a[2], b[2]), min(a[3], b[3])
    iw, ih = max(0.0, ix2 - ix1), max(0.0, iy2 - iy1)
    inter = iw * ih
    if inter <= 0:
        return 0.0
    ua = (a[2] - a[0]) * (a[3] - a[1]) + (b[2] - b[0]) * (b[3] - b[1]) - inter
    return inter / ua if ua > 0 else 0.0


class DetectionMetrics:
    """Theo dõi hiệu suất nhận diện trượt (cửa sổ ~10 giây)."""

    def __init__(self, window: int = 100) -> None:
        self.infer_ms: deque[float] = deque(maxlen=window)
        self.tp: deque[int] = deque(maxlen=window)
        self.fp: deque[int] = deque(maxlen=window)
        self.fn: deque[int] = deque(maxlen=window)
        self.conf: deque[float] = deque(maxlen=window)
        self.cls_ok: deque[int] = deque(maxlen=window)
        self.cls_total: deque[int] = deque(maxlen=window)

    def record(self, infer_ms: float, tp: int, fp: int, fn: int, avg_conf: float | None, cls_ok: int) -> None:
        self.infer_ms.append(infer_ms)
        self.tp.append(tp)
        self.fp.append(fp)
        self.fn.append(fn)
        self.cls_ok.append(cls_ok)
        self.cls_total.append(tp)
        if avg_conf is not None:
            self.conf.append(avg_conf)

    def summary(self) -> dict:
        tp, fp, fn = sum(self.tp), sum(self.fp), sum(self.fn)
        precision = tp / (tp + fp) if tp + fp else None
        recall = tp / (tp + fn) if tp + fn else None
        f1 = (2 * precision * recall / (precision + recall)) if precision and recall else None
        cls_total = sum(self.cls_total)
        return {
            "inference_ms": round(sum(self.infer_ms) / len(self.infer_ms), 3) if self.infer_ms else None,
            "precision": None if precision is None else round(precision, 4),
            "recall": None if recall is None else round(recall, 4),
            "f1": None if f1 is None else round(f1, 4),
            "avg_confidence": round(sum(self.conf) / len(self.conf), 4) if self.conf else None,
            "class_accuracy": round(sum(self.cls_ok) / cls_total, 4) if cls_total else None,
        }


class YoloDetector:
    """YOLO thật. Lớp của model (COCO hoặc model tự train) được quy về 4 lớp của hệ thống; lớp khác bị bỏ."""

    NAME_MAP = {"car": "car", "suv": "car", "motorbike": "motorbike", "motorcycle": "motorbike",
                "bus": "bus", "truck": "truck"}

    def __init__(self, weights: str, conf: float = CONF_THRESHOLD, imgsz: int = 640, device: str = "") -> None:
        from ultralytics import YOLO  # type: ignore  # noqa: WPS433 - import tuỳ chọn

        self.model = YOLO(weights)
        self.name = f"YOLO ({Path(weights).name})"
        self.conf, self.imgsz, self.device = conf, imgsz, device or None
        self.metrics = DetectionMetrics()
        self._cls = {int(i): self.NAME_MAP[n] for i, n in self.model.names.items() if n in self.NAME_MAP}
        if not self._cls:
            raise ValueError(f"Model {weights} không có lớp xe nào (car/motorbike/bus/truck)")
        self._lock = threading.Lock()  # model ultralytics không an toàn khi nhiều thread cùng predict

    def detect_frames(self, frames: list) -> list[list[Detection]]:
        t0 = time.perf_counter()
        with self._lock:
            results = self.model.predict(frames, verbose=False, conf=self.conf, imgsz=self.imgsz,
                                         classes=list(self._cls), device=self.device)
        out: list[list[Detection]] = []
        for frame, res in zip(frames, results):
            h, w = frame.shape[:2]
            out.append([
                Detection((x1 / w, y1 / h, x2 / w, y2 / h), self._cls[int(c)], float(p))
                for (x1, y1, x2, y2), c, p in zip(res.boxes.xyxy.tolist(), res.boxes.cls.tolist(),
                                                   res.boxes.conf.tolist())
            ])
        infer_ms = (time.perf_counter() - t0) * 1000.0 / max(len(frames), 1)
        confs = [d.conf for dets in out for d in dets]
        self.metrics.record(infer_ms, 0, 0, 0, sum(confs) / len(confs) if confs else None, 0)
        return out

    def detect_frame(self, frame) -> list[Detection]:
        return self.detect_frames([frame])[0]


_detector: YoloDetector | None = None
_detector_error: str | None = None
_detector_lock = threading.Lock()


def load_detector() -> tuple[YoloDetector | None, str | None]:
    """Nạp model một lần cho cả tiến trình. Trả về (detector, lỗi) — lỗi thì camera vẫn có hình nhưng không đếm xe."""
    global _detector, _detector_error
    with _detector_lock:
        if _detector is None and _detector_error is None:
            weights = settings.yolo_weights
            if not yolo_available():
                _detector_error = "Chưa cài ultralytics (pip install -r requirements-vision.txt)"
            elif not Path(weights).is_file():
                _detector_error = f"Không tìm thấy file trọng số YOLO: {weights} (đặt STCS_YOLO_WEIGHTS)"
            else:
                try:
                    _detector = YoloDetector(weights, imgsz=settings.yolo_imgsz, device=settings.yolo_device)
                    log.info("Đã nạp %s", _detector.name)
                except Exception as exc:  # pragma: no cover - phụ thuộc môi trường
                    _detector_error = f"Không nạp được YOLO: {exc}"
            if _detector_error:
                log.warning(_detector_error)
        return _detector, _detector_error


def yolo_available() -> bool:
    try:
        import ultralytics  # type: ignore  # noqa: F401

        return True
    except Exception:
        return False
