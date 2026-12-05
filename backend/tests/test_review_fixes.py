"""Khoá runtime, giới hạn gọi LLM, thống kê khi CSDL lỗi, event bus đa luồng."""
import asyncio
import threading
from datetime import datetime, timedelta, timezone

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from app.api.routes import llm as llm_routes
from app.core.deps import CurrentUser
from app.core.events import EventBus
from app.main import app
from app.services.manager import manager
from app.services.stats import StatsAccumulator


@pytest.fixture(scope="module")
def client():
    with TestClient(app) as c:
        yield c


def test_command_waits_for_tick_lock(client):
    rt = manager.get(1)
    with rt.lock:  # giả lập tick đang chạy
        t = threading.Thread(target=rt.execute, args=("EXTEND_GREEN", {"seconds": 5}, "operator"))
        t.start()
        t.join(0.3)
        assert t.is_alive(), "lệnh không được đổi FSM khi tick đang giữ khoá"
    t.join(5)
    assert not t.is_alive()


def test_llm_quota_per_user():
    llm_routes._llm_calls.clear()
    a = CurrentUser(id=1, username="a", full_name="A", role="VIEWER")
    for _ in range(llm_routes.LLM_CALLS_PER_MIN):
        llm_routes._llm_quota(a)
    with pytest.raises(HTTPException) as exc:
        llm_routes._llm_quota(a)
    assert exc.value.status_code == 429
    llm_routes._llm_quota(CurrentUser(id=2, username="b", full_name="B", role="VIEWER"))  # người khác không bị ảnh hưởng
    llm_routes._llm_calls.clear()


def test_stats_bucket_rolls_even_if_db_write_fails(monkeypatch):
    acc = StatsAccumulator(1, 5)
    acc.sample("NORTH", 50.0, 10.0)
    start = acc.bucket_start

    def boom():
        raise RuntimeError("db down")

    monkeypatch.setattr(acc, "flush", boom)
    later = start + timedelta(minutes=12)
    with pytest.raises(RuntimeError):
        acc.maybe_flush(later)
    assert acc.bucket_start > start
    assert acc.acc["NORTH"].d_n == 0
    assert acc.maybe_flush(later) is False  # không thử ghi lại mỗi giây


def test_bus_publish_from_worker_thread_is_delivered_on_loop():
    loop = asyncio.new_event_loop()
    bus = EventBus()

    async def setup():
        bus.bind(asyncio.get_running_loop())
        return bus.subscribe()

    sub = loop.run_until_complete(setup())
    t = threading.Thread(target=bus.publish, args=({"type": "log"},))
    t.start()
    t.join()
    assert sub.queue.empty()  # chưa ghi thẳng từ thread khác
    loop.run_until_complete(asyncio.sleep(0))
    assert sub.queue.get_nowait() == {"type": "log"}
    loop.close()
