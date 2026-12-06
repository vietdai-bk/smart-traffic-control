"""WebSocket hub /ws/live (US03-T02, US06-T04, NFR01, NFR05).

Client gửi {"type":"subscribe","intersection_id":N} để nhận snapshot (4 Hz) + frames (10 Hz) của nút giao;
các sự kiện toàn cục (alert, incident, summary, log) được gửi tới mọi client.
"""
from __future__ import annotations

import asyncio
import json
import logging
import struct

from fastapi import APIRouter, WebSocket, WebSocketDisconnect

from app.core.events import bus
from app.core.rbac import Perm, has_perm
from app.core.deps import user_from_ticket
from app.core.tickets import ws_purpose
from app.db.session import SessionLocal
from app.models.user import User
from app.services.manager import manager
from app.vision_engine import trafficsim

log = logging.getLogger("stcs.ws")
router = APIRouter()
RECHECK_S = 30.0


def _still_valid(uid: int, tv: int, role: str) -> bool:
    """Tài khoản bị khoá / đăng xuất / đổi mật khẩu hay vai trò → đóng kết nối đang mở."""
    with SessionLocal() as db:
        u = db.get(User, uid)
        return bool(u and u.is_active and u.token_version == tv and u.role == role)


@router.websocket("/ws/edge")
async def edge(ws: WebSocket):
    """Edge agent (máy chạy TrafficSim + YOLO) đẩy kết quả lên, server trả lệnh đèn. Xác thực: Bearer STCS_EDGE_TOKEN.
    Mỗi tin nhị phân: uint32 big-endian độ dài JSON + JSON + các JPEG nối liền (độ dài ghi trong JSON).
    Mỗi tin được trả một ack (kèm lệnh đèn nếu có, và `want`: các camera đang có người xem — edge chỉ gửi ảnh
    của chúng) để edge không gửi dồn quá băng thông upload."""
    if not trafficsim.edge_authorized(ws.headers.get("authorization")):
        await ws.close(code=1008)
        return
    await ws.accept()
    links: dict[str, trafficsim.EdgeLink] = {}
    try:
        while True:
            data = await ws.receive_bytes()
            (n,) = struct.unpack(">I", data[:4])
            msg = json.loads(data[4:4 + n])
            label = str(msg.get("sim"))
            link = links.get(label) or trafficsim.edge_link(label)
            if link is None:
                await ws.close(code=1008, reason=f"TrafficSim {label} không được phép")
                return
            if label not in links:
                links[label] = link
                log.info("Edge agent đẩy dữ liệu TrafficSim %s", label)
            link.ingest(msg, data[4 + n:])
            await ws.send_text(json.dumps({"ack": msg.get("seq"), "sim": label, "target": link.take_target(),
                                           "want": link.watched()}))
    except WebSocketDisconnect:
        pass
    except Exception as exc:  # tin hỏng từ edge: đóng kết nối, edge tự nối lại
        log.warning("Edge agent gửi dữ liệu lỗi: %s", exc)
        await ws.close(code=1003)
    finally:
        for link in links.values():
            link.edge_gone()


@router.websocket("/ws/live")
async def live(ws: WebSocket):
    # Vé lấy từ POST /api/auth/ticket — không đặt JWT trên URL (bị ghi vào access log)
    ticket = ws.query_params.get("ticket")
    db = SessionLocal()
    try:
        user = user_from_ticket(db, ticket, ws_purpose())
        identity = (user.username, user.role) if user else None
        uid, tv = (user.id, user.token_version) if user else (None, None)
    finally:
        db.close()
    if identity is None or not (has_perm(identity[1], Perm.LIVE_VIEW) or has_perm(identity[1], Perm.STATS_VIEW)):
        await ws.close(code=4401)
        return
    # Người xem dữ liệu (không có live:view) chỉ nhận tổng hợp/cảnh báo, không nhận khung hình camera (NFR15)
    live_ok = has_perm(identity[1], Perm.LIVE_VIEW)
    await ws.accept()
    sub = bus.subscribe(username=identity[0], role=identity[1])
    await ws.send_text(json.dumps({"type": "hello", "user": identity[0], "summary": manager.summary()},
                                  ensure_ascii=False))

    async def receiver():
        while True:
            raw = await ws.receive_text()
            try:
                msg = json.loads(raw)
            except ValueError:
                continue
            if not isinstance(msg, dict):
                continue
            if msg.get("type") == "subscribe":
                iid = msg.get("intersection_id")
                try:
                    sub.intersection_id = int(iid) if iid is not None else None
                except (TypeError, ValueError):
                    continue  # dữ liệu sai từ client không được làm sập kết nối
                rt = manager.get(sub.intersection_id) if sub.intersection_id else None
                if rt and live_ok:
                    await ws.send_text(json.dumps(rt.snapshot_message(), ensure_ascii=False))
            elif msg.get("type") == "ping":
                await ws.send_text(json.dumps({"type": "pong", "t": msg.get("t")}))

    async def sender():
        while True:
            event = await sub.queue.get()
            if not live_ok and event.get("type") in ("frames", "snapshot"):
                continue
            await ws.send_text(json.dumps(event, ensure_ascii=False, separators=(",", ":")))

    async def watcher():
        while True:
            await asyncio.sleep(RECHECK_S)
            try:
                ok = await asyncio.to_thread(_still_valid, uid, tv, identity[1])
            except Exception:  # CSDL lỗi tạm thời không phải lý do đá người dùng ra
                log.warning("Không kiểm tra lại được phiên WebSocket của %s", identity[0])
                continue
            if not ok:
                await ws.close(code=4401)
                return

    tasks = [asyncio.create_task(receiver()), asyncio.create_task(sender()), asyncio.create_task(watcher())]
    try:
        done, pending = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        for t in done:
            exc = t.exception()
            if exc and not isinstance(exc, WebSocketDisconnect):
                log.debug("WebSocket đóng: %s", exc)
    finally:
        for t in tasks:
            t.cancel()
        bus.unsubscribe(sub)
