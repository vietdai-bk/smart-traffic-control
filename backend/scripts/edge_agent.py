"""Edge agent: chạy ở máy có TrafficSim + GPU, đẩy kết quả YOLO + ảnh camera lên web trên cloud (Render).

    STCS_EDGE_TOKEN=<khoá như trên Render> python -m scripts.edge_agent --server wss://<app>.onrender.com \\
        --sim 127.0.0.1:9000 --sim 127.0.0.1:9001

Agent tự mở kết nối ra ngoài (không cần mở cổng/tunnel). Mỗi lượt: số liệu + hộp YOLO của khung mới; nhận lệnh
đèn từ server và gửi xuống sim. Mất mạng/sim → tự nối lại.
Băng thông upload nhà thường nhỏ: chờ server ack (tối đa 2 lượt chưa ack, không xếp hàng), ảnh JPEG chỉ kèm khi
đường truyền rảnh và mỗi lượt một camera — tốc độ ảnh trên web tự khớp với băng thông.
"""
from __future__ import annotations

import argparse
import json
import logging
import os
import struct
import time

from websockets.exceptions import ConnectionClosed
from websockets.sync.client import connect

from app.vision_engine import trafficsim
from app.vision_engine.trafficsim import SIM_CAMERAS, SimLink

log = logging.getLogger("stcs.edge")


CAMS = list(SIM_CAMERAS.values())


def build_message(link: SimLink, sent: dict[str, float], jpeg_cam: str | None = None, seq: int = 0) -> bytes:
    """Gói một lượt cho /ws/edge: chỉ các khung chưa gửi; kèm JPEG của riêng camera `jpeg_cam`."""
    frames, jpegs = [], []
    for cam in CAMS:
        f = link.frame(cam)
        if f is None or f.at <= sent.get(cam, 0.0):
            continue
        sent[cam] = f.at
        item = {"camera": cam, "frame_no": f.frame_no, "fps": round(f.fps, 2), "kbps": round(f.kbps, 1),
                "width": f.width, "height": f.height,
                "dets": [[*(round(v, 4) for v in d.box), d.cls, round(d.conf, 3)] for d in f.dets]}
        if f.jpeg and cam == jpeg_cam:
            item["jpeg_len"] = len(f.jpeg)
            jpegs.append(f.jpeg)
        frames.append(item)
    det = link.detector
    msg = {
        "seq": seq, "sim": link.label, "connected": link.connected, "error": link.error, "rtt_ms": link.rtt_ms,
        "state": link.state if link.connected else {}, "model": det.name if det else None,
        "detector_error": link.detector_error, "vision_error": link.vision_error,
        "metrics": det.metrics.summary() if det else {}, "frames": frames,
    }
    head = json.dumps(msg).encode()
    return struct.pack(">I", len(head)) + head + b"".join(jpegs)


def run(server: str, token: str, sims: list[str]) -> None:
    links = {}
    for s in sims:
        host, port, _ = trafficsim.parse_url(f"trafficsim://{s}")
        link = SimLink(host, port)  # nối thẳng tới sim trên máy này
        link.acquire()
        links[link.label] = link
    url = server.rstrip("/") + "/ws/edge"
    backoff = 1.0
    while True:
        try:
            with connect(url, additional_headers={"Authorization": f"Bearer {token}"}, max_size=None,
                         open_timeout=15) as ws:
                log.info("Đã kết nối %s, đẩy dữ liệu %s", url, ", ".join(links))
                backoff = 1.0
                sent = {label: {} for label in links}
                seq, inflight, turn = 0, 0, 0
                while True:
                    t0 = time.time()
                    while True:  # ack + lệnh đèn từ server
                        try:
                            cmd = json.loads(ws.recv(timeout=0))
                        except TimeoutError:
                            break
                        inflight = max(0, inflight - 1)
                        link = links.get(cmd.get("sim"))
                        if link and cmd.get("target") in ("NS_GREEN", "EW_GREEN", "AUTO"):
                            log.info("Lệnh đèn %s → %s", cmd["sim"], cmd["target"])
                            link.set_target(cmd["target"])
                    if inflight <= len(links):  # tối đa ~2 lượt đang trên đường, còn lại bỏ (không dồn hàng)
                        jpeg_cam = CAMS[turn % len(CAMS)] if inflight == 0 else None
                        turn += jpeg_cam is not None
                        for label, link in links.items():
                            seq += 1
                            ws.send(build_message(link, sent[label], jpeg_cam, seq))
                            inflight += 1
                    time.sleep(max(0.0, 1.0 / trafficsim.FRAME_HZ - (time.time() - t0)))
        except (OSError, ConnectionClosed, TimeoutError) as exc:
            log.warning("Mất kết nối tới server (%s) — thử lại sau %.0f s", exc, backoff)
        time.sleep(backoff)
        backoff = min(backoff * 2, 30.0)


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--server", required=True, help="ví dụ wss://stcs.onrender.com (local: ws://127.0.0.1:8010)")
    p.add_argument("--sim", action="append", help="host:port của app TrafficSim (lặp lại được); mặc định 127.0.0.1:9000")
    p.add_argument("--jpeg-width", type=int, default=640, help="chiều rộng ảnh gửi lên web")
    a = p.parse_args()
    token = os.environ.get("STCS_EDGE_TOKEN", "")
    if not token:
        p.error("Thiếu biến môi trường STCS_EDGE_TOKEN (cùng giá trị đặt trên server)")
    trafficsim.WEB_SIZE = (a.jpeg_width, a.jpeg_width * 9 // 16)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)-7s %(name)s: %(message)s")
    run(a.server, token, a.sim or ["127.0.0.1:9000"])


if __name__ == "__main__":
    main()
