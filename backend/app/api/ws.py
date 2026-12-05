"""WebSocket hub /ws/live (US03-T02, US06-T04, NFR01, NFR05).

Client gửi {"type":"subscribe","intersection_id":N} để nhận snapshot (4 Hz) + frames (10 Hz) của nút giao;
các sự kiện toàn cục (alert, incident, summary, log) được gửi tới mọi client.
"""
from __future__ import annotations

import asyncio
import json
import logging

from fastapi import APIRouter, WebSocket, WebSocketDisconnect

from app.core.events import bus
from app.core.rbac import Perm, has_perm
from app.core.deps import user_from_ticket
from app.core.tickets import ws_purpose
from app.db.session import SessionLocal
from app.models.user import User
from app.services.manager import manager

log = logging.getLogger("stcs.ws")
router = APIRouter()
RECHECK_S = 30.0


def _still_valid(uid: int, tv: int, role: str) -> bool:
    """Tài khoản bị khoá / đăng xuất / đổi mật khẩu hay vai trò → đóng kết nối đang mở."""
    with SessionLocal() as db:
        u = db.get(User, uid)
        return bool(u and u.is_active and u.token_version == tv and u.role == role)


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
