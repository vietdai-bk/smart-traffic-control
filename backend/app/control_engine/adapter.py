"""Traffic Signal Controller Adapter (US08-T02/T03).

Lớp trừu tượng giữa phần mềm và bộ điều khiển đèn hiện trường. Mỗi trạng thái đèn được gửi xuống bộ điều khiển và
phải nhận ACK. Hiện thực hiện có: `TrafficSimSignalController` (app.vision_engine.trafficsim) điều khiển đèn của
app mô phỏng TrafficSim. Có thể thêm adapter NTCIP/UTMC/Modbus thật mà không đổi phần còn lại (NFR11).
"""
from __future__ import annotations

import time
from abc import ABC, abstractmethod
from dataclasses import dataclass

from app.control_engine.phases import Color


@dataclass
class Ack:
    ok: bool
    seq: int
    latency_ms: float
    error: str | None = None

    def to_dict(self) -> dict:
        return {"ok": self.ok, "seq": self.seq, "latency_ms": round(self.latency_ms, 1), "error": self.error}


class TrafficSignalControllerAdapter(ABC):
    def __init__(self, endpoint: str, model: str) -> None:
        self.endpoint = endpoint
        self.model = model
        self.last_heartbeat_at: float = time.time()
        self.last_ack: Ack | None = None
        self.consecutive_failures = 0

    @abstractmethod
    def apply_state(self, heads: dict[str, Color], mode: str) -> Ack: ...

    @abstractmethod
    def poll_heartbeat(self) -> bool: ...

    @abstractmethod
    def ping(self) -> Ack: ...

    @property
    @abstractmethod
    def fault(self) -> str | None: ...

    def close(self) -> None:
        """Giải phóng kết nối khi gỡ nút giao."""
