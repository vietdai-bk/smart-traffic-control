"""Edge agent: chạy ở máy có TrafficSim + GPU, đẩy kết quả YOLO + ảnh camera lên web trên cloud (Render).

    STCS_EDGE_TOKEN=<khoá như trên Render> python -m scripts.edge_agent --server wss://<app>.onrender.com \\
        --sim 127.0.0.1:9000 --sim 127.0.0.1:9001

Agent tự mở kết nối ra ngoài (không cần mở cổng/tunnel). Mỗi lượt: số liệu + hộp YOLO của khung mới; nhận lệnh
đèn từ server và gửi xuống sim. Mất mạng/sim → tự nối lại.
Băng thông upload nhà thường nhỏ: chờ server ack, không xếp hàng. Ảnh gửi theo bộ: JPEG cùng một khung của các
camera đang có người xem trên web (server báo trong ack, `want`; không ai xem thì không gửi ảnh), tối đa
JPEG_INFLIGHT bộ chưa ack — tốc độ ảnh trên web tự khớp với băng thông; phóng to một hướng thì hướng đó nhanh hơn.
"""
from __future__ import annotations

import argparse
import json
import logging
import os
import struct
import time
from collections.abc import Collection

from websockets.exceptions import ConnectionClosed, InvalidStatus
from websockets.sync.client import connect

from app.vision_engine import trafficsim
from app.vision_engine.trafficsim import SIM_CAMERAS, SimLink

log = logging.getLogger("stcs.edge")


CAMS = list(SIM_CAMERAS.values())
JPEG_INFLIGHT = 1  # số bộ ảnh tối đa đang trên đường; upload nhà là nút thắt nên gối thêm bộ chỉ làm ảnh chờ lâu hơn


def build_message(link: SimLink, sent: dict[str, float], jpeg_cams: Collection[str] = (), seq: int = 0) -> bytes:
    """Gói một lượt cho /ws/edge: chỉ các khung chưa gửi; kèm JPEG của các camera `jpeg_cams` có khung mới."""
    frames, jpegs = [], []
    for cam in CAMS:
        f = link.frame(cam)
        if f is None or f.at <= sent.get(cam, 0.0):
            continue
        sent[cam] = f.at
        item = {"camera": cam, "frame_no": f.frame_no, "fps": round(f.fps, 2), "kbps": round(f.kbps, 1),
                "width": f.width, "height": f.height,
                "dets": [[*(round(v, 4) for v in d.box), d.cls, round(d.conf, 3)] for d in f.dets]}
        if f.jpeg and cam in jpeg_cams:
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
                want: dict[str, list[str]] = {}  # camera đang được xem trên web, theo từng sim (server báo trong ack)
                seq, inflight = 0, 0
                jpeg_wait: dict[int, tuple[float, int]] = {}  # seq tin mang ảnh chưa ack → (lúc gửi, số byte)
                stat_at, stat_n, stat_bytes, stat_ms = time.time(), 0, 0, 0.0
                while True:
                    t0 = time.time()
                    while True:  # ack + lệnh đèn từ server
                        try:
                            cmd = json.loads(ws.recv(timeout=0))
                        except TimeoutError:
                            break
                        inflight = max(0, inflight - 1)
                        sent_at, nbytes = jpeg_wait.pop(cmd.get("ack"), (0.0, 0))
                        if sent_at:
                            stat_n, stat_bytes, stat_ms = stat_n + 1, stat_bytes + nbytes, stat_ms + (time.time() - sent_at) * 1000
                        if isinstance(cmd.get("want"), list):
                            want[cmd.get("sim")] = cmd["want"]
                        link = links.get(cmd.get("sim"))
                        if link and cmd.get("target") in ("NS_GREEN", "EW_GREEN", "AUTO"):
                            log.info("Lệnh đèn %s → %s", cmd["sim"], cmd["target"])
                            link.set_target(cmd["target"])
                    # tin số liệu nhỏ: cho ~3 lượt trên đường rồi bỏ (không dồn hàng)
                    if inflight <= (JPEG_INFLIGHT + 1) * len(links):
                        for label, link in links.items():
                            seq += 1
                            jpeg_ok = len(jpeg_wait) < JPEG_INFLIGHT * len(links)
                            data = build_message(link, sent[label], want.get(label, CAMS) if jpeg_ok else (), seq)
                            ws.send(data)
                            inflight += 1
                            if len(data) > 4 + int.from_bytes(data[:4], "big"):  # có ảnh nối sau JSON
                                jpeg_wait[seq] = (time.time(), len(data))
                    if time.time() - stat_at >= 10 and stat_n:  # đo để biết lag do băng thông upload hay độ trễ mạng
                        dt = time.time() - stat_at
                        log.info("Ảnh lên web: %.1f bộ/s, %.0f KB/bộ, upload %.0f KB/s, gửi→ack %.0f ms",
                                 stat_n / dt, stat_bytes / stat_n / 1024, stat_bytes / dt / 1024, stat_ms / stat_n)
                        stat_at, stat_n, stat_bytes, stat_ms = time.time(), 0, 0, 0.0
                    time.sleep(max(0.0, 1.0 / trafficsim.FRAME_HZ - (time.time() - t0)))
        except InvalidStatus as exc:
            if exc.response.status_code == 403:  # sai khoá: thử lại cũng vô ích
                raise SystemExit("Server từ chối STCS_EDGE_TOKEN (HTTP 403) — khoá không khớp Render → Environment;"
                                 " xoá .env.edge rồi chạy lại ./run_edge.sh để nhập khoá mới")
            log.warning("Server trả HTTP %s — thử lại sau %.0f s", exc.response.status_code, backoff)
        except (OSError, ConnectionClosed, TimeoutError) as exc:
            log.warning("Mất kết nối tới server (%s) — thử lại sau %.0f s", exc, backoff)
        time.sleep(backoff)
        backoff = min(backoff * 2, 30.0)


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--server", required=True, help="ví dụ wss://stcs.onrender.com (local: ws://127.0.0.1:8010)")
    p.add_argument("--sim", action="append", help="host:port của app TrafficSim (lặp lại được); mặc định 127.0.0.1:9000")
    p.add_argument("--jpeg-width", type=int, default=480, help="chiều rộng ảnh gửi lên web")
    p.add_argument("--jpeg-quality", type=int, default=55, help="chất lượng JPEG gửi lên web (1–100)")
    a = p.parse_args()
    token = os.environ.get("STCS_EDGE_TOKEN", "")
    if not token:
        p.error("Thiếu biến môi trường STCS_EDGE_TOKEN (cùng giá trị đặt trên server)")
    trafficsim.WEB_SIZE = (a.jpeg_width, a.jpeg_width * 9 // 16)
    trafficsim.WEB_QUALITY = max(1, min(100, a.jpeg_quality))
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)-7s %(name)s: %(message)s")
    try:
        run(a.server, token, a.sim or ["127.0.0.1:9000"])
    except KeyboardInterrupt:
        log.info("Đã dừng edge agent")


if __name__ == "__main__":
    main()
