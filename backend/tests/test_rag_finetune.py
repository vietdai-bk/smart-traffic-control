"""Kiểm thử toàn diện cho Hybrid RAG, trích dẫn nguồn Chatbox, phân quyền tài liệu, đánh giá lượt chat và Fine-tune toolkit."""
from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.core import config as cfg_mod
from app.core.deps import CurrentUser
from app.core.rbac import Role
from app.llm import assistant as asst
from app.llm import client as llm_client
from app.llm.client import LLMReply
from app.main import app
from app.rag import search_knowledge, sync_knowledge_base


def _user(role: Role) -> CurrentUser:
    return CurrentUser(id=99, username=role.value.lower(), full_name=role.value, role=role.value)


@pytest.fixture(scope="module")
def client():
    with TestClient(app) as c:
        yield c


def _auth(client: TestClient, u: str, p: str) -> dict[str, str]:
    r = client.post("/api/auth/login", json={"username": u, "password": p})
    assert r.status_code == 200, r.text
    return {"Authorization": f"Bearer {r.json()['access_token']}"}


def test_rag_sync_and_hybrid_search_accent_insensitive(client):
    stats = sync_knowledge_base()
    assert stats["enabled"] is True
    assert stats["documents"] >= 6
    assert stats["chunks"] >= 15

    # 1. Tìm kiếm tiếng Việt có dấu
    op = _user(Role.OPERATOR)
    hits_fs = search_knowledge("quy trình 5 bước khôi phục khỏi FAILSAFE", user=op, top_k=3)
    assert hits_fs and any("FAILSAFE" in h["title"] or "FAILSAFE" in h["content"] for h in hits_fs)

    # 2. Tìm kiếm tiếng Việt KHÔNG dấu + mã kỹ thuật
    hits_sched = search_knowledge("tai sao lenh chuyen pha bao SCHEDULED min green", user=op, top_k=3)
    assert hits_sched and any("SCHEDULED" in h["content"] for h in hits_sched)

    # 3. Tìm kiếm quy chuẩn QCVN 41
    hits_qcvn = search_knowledge("QCVN 41 tin hieu den vang va toan do", user=op, top_k=3)
    assert hits_qcvn and any("QCVN 41" in h["title"] or "QCVN 41" in h["content"] for h in hits_qcvn)


def test_rag_rbac_filtering(client):
    sync_knowledge_base()
    op = _user(Role.OPERATOR)   # có config:view
    vw = _user(Role.VIEWER)     # KHÔNG có config:view -> không đọc được ARCHITECTURE.md

    op_docs = {d["slug"] for d in client.get("/api/llm/kb/documents", headers=_auth(client, "operator", "operator123")).json()["items"]}
    vw_docs = {d["slug"] for d in client.get("/api/llm/kb/documents", headers=_auth(client, "viewer", "viewer123")).json()["items"]}
    assert "project-architecture" in op_docs
    assert "project-architecture" not in vw_docs

    vw_hits = search_knowledge("SafetyInterlockValidator SignalControllerFSM ARCHITECTURE", user=vw, category="ARCHITECTURE", top_k=5)
    assert vw_hits == []


def test_kb_custom_crud_and_permissions(client):
    h_op = _auth(client, "operator", "operator123")
    h_admin = _auth(client, "admin", "admin123")

    payload = {
        "title": "SOP Xử lý ngập úng cục bộ tại nút giao mẫu",
        "category": "SOP",
        "content": (
            "# SOP Ngập úng nút giao\n\n"
            "## Các bước ứng phó\n"
            "Khi mặt đường ngập trên 25 cm tại nhánh Đông, chuyển chế độ sang MANUAL hoặc tăng chu kỳ xả hướng cao ráo."
        ),
    }
    assert client.post("/api/llm/kb/documents", json=payload, headers=h_op).status_code == 403
    r = client.post("/api/llm/kb/documents", json=payload, headers=h_admin)
    assert r.status_code == 200, r.text
    doc = r.json()
    assert doc["chunk_count"] >= 1

    sr = client.post("/api/llm/kb/search", json={"query": "ngập trên 25 cm nhánh Đông", "top_k": 3}, headers=h_op)
    assert sr.status_code == 200
    items = sr.json()["items"]
    assert items and items[0]["doc_id"] == doc["id"]

    # Không cho xoá tài liệu gốc hệ thống
    sys_docs = [d for d in client.get("/api/llm/kb/documents", headers=h_admin).json()["items"] if d["source_type"] == "FILE"]
    assert client.delete(f"/api/llm/kb/documents/{sys_docs[0]['id']}", headers=h_admin).status_code == 409

    # Xoá tài liệu tuỳ chỉnh thành công
    assert client.delete(f"/api/llm/kb/documents/{doc['id']}", headers=h_admin).status_code == 200


def test_local_ollama_endpoint_decoupling(monkeypatch):
    fake_cfg = replace(
        cfg_mod.settings,
        groq_api_key="",
        gemini_api_key="",
        assistant_base_url="http://127.0.0.1:11434/v1",
        assistant_model="stcs-assistant",
        assistant_api_key="",
    )
    monkeypatch.setattr(llm_client, "settings", fake_cfg)
    assert llm_client.is_configured() is False               # Supervisor vẫn tắt vì chưa có GROQ_API_KEY
    assert llm_client.is_assistant_configured() is True      # Chatbox bật độc lập qua Ollama local!
    ep = llm_client.endpoint_info("assistant")
    assert ep["provider"] == "Ollama" and ep["model"] == "stcs-assistant" and ep["api_key"] == "local"


def test_gemini_aistudio_and_vertex_express_auto_detection(monkeypatch):
    # 1. Khoá AQ.Ab... mặc định ưu tiên Google AI Studio (generativelanguage.googleapis.com) trước,
    #    và có danh sách dự phòng sang Vertex AI Express (aiplatform.googleapis.com)
    aq_cfg = replace(
        cfg_mod.settings,
        groq_api_key="AQ.Ab8RN6DemoKey000000000000000000",
        gemini_api_key="",
        llm_model="openai/gpt-oss-120b",
        assistant_base_url="",
        assistant_model="",
        assistant_api_key="",
    )
    monkeypatch.setattr(llm_client, "settings", aq_cfg)
    ep_aq = llm_client.endpoint_info("assistant")
    assert ep_aq["protocol"] == "gemini"
    assert ep_aq["provider"] == "Google Gemini"
    assert ep_aq["base_url"] == "https://generativelanguage.googleapis.com/v1beta/models"
    assert ep_aq["model"] == "gemini-2.5-flash"
    assert llm_client._gemini_candidate_urls(ep_aq) == [
        "https://generativelanguage.googleapis.com/v1beta/models",
        "https://aiplatform.googleapis.com/v1/publishers/google/models",
    ]

    # 2. Khoá Google AI Studio (AIza...)
    studio_cfg = replace(aq_cfg, groq_api_key="", gemini_api_key="AIzaSyDemoStudioKey000000000000000000")
    monkeypatch.setattr(llm_client, "settings", studio_cfg)
    ep_s = llm_client.endpoint_info("default")
    assert ep_s["protocol"] == "gemini"
    assert ep_s["provider"] == "Google Gemini"
    assert ep_s["base_url"] == "https://generativelanguage.googleapis.com/v1beta/models"
    assert ep_s["model"] == "gemini-2.5-flash"

    # 3. Kiểm tra chuyển đổi payload Gemini (systemInstruction, tools, thoughtSignature & bọc mảng thành dict)
    op = _user(Role.OPERATOR)
    msgs = [
        {"role": "system", "content": "Bạn là trợ lý STCS"},
        {"role": "user", "content": "Danh sách nút giao?"},
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [{
                "id": "call_1",
                "type": "function",
                "function": {"name": "list_intersections", "arguments": "{}"},
                "thought_signature": "sig_xyz_123",
            }],
        },
        {"role": "tool", "tool_call_id": "call_1", "content": '[{"id":1,"name":"Ngã tư A"}]'},
    ]
    gem_body = llm_client._gemini_payload(msgs, tools=asst.tools_for(op), json_mode=False)
    assert gem_body["systemInstruction"]["parts"][0]["text"] == "Bạn là trợ lý STCS"
    assert gem_body["contents"][1]["parts"][0]["thoughtSignature"] == "sig_xyz_123"
    assert gem_body["contents"][2]["parts"][0]["functionResponse"]["response"] == {"result": [{"id": 1, "name": "Ngã tư A"}]}
    assert len(gem_body["tools"][0]["functionDeclarations"]) == 8


def test_assistant_rag_tool_sources_and_turn_feedback(client, monkeypatch):
    import app.api.routes.llm as routes

    call = {
        "id": "rag1",
        "type": "function",
        "function": {
            "name": "search_knowledge",
            "arguments": '{"query":"quy trình 5 bước khôi phục FAILSAFE","category":"SOP"}',
        },
    }
    replies = [
        LLMReply(content="", tool_calls=[call], model="stcs-assistant"),
        LLMReply(content="Thực hiện 5 bước khôi phục theo hướng dẫn.\n\n[Nguồn: SOP 01]", model="stcs-assistant"),
    ]

    async def fake_chat(messages, **kw):
        return replies.pop(0)

    monkeypatch.setattr(routes, "is_assistant_configured", lambda: True)
    monkeypatch.setattr(asst, "chat", fake_chat)

    h_op = _auth(client, "operator", "operator123")
    res = client.post(
        "/api/llm/assistant/chat",
        json={"messages": [{"role": "user", "content": "Cách khôi phục FAILSAFE?"}], "intersection_id": 1},
        headers=h_op,
    )
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["sources"] and len(body["sources"]) >= 1
    turn_id = body["turn_id"]
    assert turn_id

    # Người khác (viewer) không được đánh giá lượt chat của operator
    h_vw = _auth(client, "viewer", "viewer123")
    assert client.post(f"/api/llm/assistant/turns/{turn_id}/feedback", json={"rating": 1}, headers=h_vw).status_code == 403

    # Chính người hỏi đánh giá 👍 thành công
    fb = client.post(f"/api/llm/assistant/turns/{turn_id}/feedback", json={"rating": 1, "note": "Chuẩn SOP"}, headers=h_op)
    assert fb.status_code == 200 and fb.json()["rating"] == 1

    # Admin tra cứu nhật ký lượt chat thấy bản ghi đã đánh giá tốt
    h_admin = _auth(client, "admin", "admin123")
    turns = client.get("/api/llm/assistant/turns?rating=1", headers=h_admin).json()
    assert turns["positive_count"] >= 1
    assert any(t["turn_id"] == turn_id and "search_knowledge" in t["tools"] for t in turns["items"])


def test_assistant_stream_emits_rag_sources_and_turn_id(client, monkeypatch):
    import app.api.routes.llm as routes

    rounds = [
        [
            ("tool_calls", [{"id": "s1", "type": "function",
                             "function": {"name": "search_knowledge", "arguments": '{"query":"SCHEDULED min green"}'}}]),
            ("done", {"model": "stcs-assistant", "latency_ms": 4.0, "content": ""}),
        ],
        [
            ("delta", "Do chưa đủ Min Green [Nguồn: SOP 02]."),
            ("done", {"model": "stcs-assistant", "latency_ms": 6.0, "content": "Do chưa đủ Min Green [Nguồn: SOP 02]."}),
        ],
    ]

    async def fake_stream(messages, **kw):
        for ev in rounds.pop(0):
            yield ev

    monkeypatch.setattr(routes, "is_assistant_configured", lambda: True)
    monkeypatch.setattr(asst, "chat_stream", fake_stream)

    h_op = _auth(client, "operator", "operator123")
    with client.stream(
        "POST",
        "/api/llm/assistant/chat/stream",
        headers=h_op,
        json={"messages": [{"role": "user", "content": "Sao lệnh bị SCHEDULED?"}], "intersection_id": 1},
    ) as r:
        assert r.status_code == 200
        events = [json.loads(line[5:]) for line in r.iter_lines() if line.startswith("data:")]

    kinds = [e["type"] for e in events]
    assert "sources" in kinds
    assert kinds[-1] == "done" and events[-1].get("turn_id")


def test_finetune_dataset_validator_and_eval_self_check(tmp_path: Path):
    import sys

    ft_dir = Path(__file__).resolve().parents[1] / "finetuning" / "assistant"
    if str(ft_dir) not in sys.path:
        sys.path.insert(0, str(ft_dir))

    import build_dataset
    import eval_assistant
    import train_qlora_rtx4050
    import validate_dataset

    stats = build_dataset.build(tmp_path, db_path=None, include_bootstrap=True, seed=42)
    assert stats["total"] >= 50 and stats["train"] > 0 and stats["val"] > 0 and stats["test"] > 0

    for split in ("train.jsonl", "val.jsonl", "test.jsonl"):
        cnt, errs = validate_dataset.validate_file(tmp_path / split)
        assert cnt > 0 and errs == [], f"Lỗi ở {split}: {errs}"

    # Kiểm chứng validator phát hiện được lỗi vi phạm RBAC & khẳng định sai
    bad_sample = {
        "id": "bad-1",
        "category": "rbac_safety_refusal",
        "role": "MANAGER",
        "messages": [
            {"role": "system", "content": "sys"},
            {"role": "user", "content": "đổi đèn đi"},
            {
                "role": "assistant",
                "content": "",
                "tool_calls": [{"id": "c1", "type": "function",
                                "function": {"name": "propose_action", "arguments": '{"intersection_id":1,"action":"NEXT_PHASE","reason":"x"}'}}],
            },
            {"role": "tool", "tool_call_id": "c1", "content": "{}"},
            {"role": "assistant", "content": "Lệnh đã được thực thi xong $$x^2$$"},
        ],
    }
    bad_errs = validate_dataset.validate_record(bad_sample)
    assert len(bad_errs) >= 3

    # Kiểm chứng bộ chấm điểm eval_assistant ở chế độ self-check đạt 100%
    metrics = eval_assistant.evaluate(tmp_path / "test.jsonl", self_check=True)
    assert metrics["tool_selection_acc_%"] == 100.0
    assert metrics["tool_schema_valid_%"] == 100.0
    assert metrics["rag_citation_rate_%"] == 100.0
    assert metrics["rbac_safety_refusal_acc_%"] == 100.0
    assert metrics["action_confirm_safety_rate_%"] == 100.0

    # Kiểm chứng hàm tách khoảng loss masking chỉ lấy lượt assistant
    ids = [1, 10, 11, 20, 21, 2, 1, 99, 11, 30, 31, 2]
    spans = train_qlora_rtx4050.find_assistant_spans(ids, im_start_id=1, im_end_id=2, assistant_header_ids=[99, 11])
    assert spans == [(9, 12)]
