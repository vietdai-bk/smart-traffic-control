"""LLM Supervisor (tầng 3), trợ lý vận hành và báo cáo tự động — Groq."""
from __future__ import annotations

import time
from typing import Literal

import json

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app.core.audit import audit
from app.core.config import settings
from app.core.deps import CurrentUser, client_ip, get_current_user, require
from app.core.rbac import Perm
from app.db.session import get_db
from app.llm import assistant
from app.llm.client import LLMError, endpoint_info, is_assistant_configured, is_configured
from app.llm.supervisor import MODE_LABELS, STRATEGIES, decision_out, supervisor
from app.models.llm import AssistantTurn, LlmDecision
from app.rag import (
    CATEGORIES as KB_CATEGORIES,
    delete_custom_document,
    kb_stats,
    list_documents,
    search_knowledge,
    sync_knowledge_base,
    upsert_custom_document,
)
from app.services.manager import manager

router = APIRouter(prefix="/llm", tags=["LLM"])


def _assistant_ready() -> bool:
    return is_configured() or is_assistant_configured()


def _rt(iid: int):
    rt = manager.get(iid)
    if rt is None:
        raise HTTPException(404, "Nút giao không tồn tại hoặc đang tắt")
    return rt


@router.get("/info")
def info(_: CurrentUser = Depends(get_current_user)):
    sup_ep = endpoint_info("default")
    asst_ep = endpoint_info("assistant")
    sup_ready = is_configured()
    asst_ready = _assistant_ready()
    return {
        "provider": sup_ep["provider"],
        "configured": sup_ready,
        "model": sup_ep["model"],
        "assistant_provider": asst_ep["provider"],
        "assistant_configured": asst_ready,
        "assistant_model": asst_ep["model"],
        "interval_s": settings.llm_interval_s,
        "timeout_s": settings.llm_timeout_s,
        "modes": [{"id": k, "label": v} for k, v in MODE_LABELS.items()],
        "strategies": [{"id": k, "label": v} for k, v in STRATEGIES.items()],
        "rag": kb_stats(),
    }


class SupervisorModeIn(BaseModel):
    mode: Literal["OFF", "ADVISORY", "AUTONOMOUS"]
    confirm: bool = False


@router.post("/{iid}/mode")
def set_supervisor_mode(iid: int, body: SupervisorModeIn, request: Request, db: Session = Depends(get_db),
                        cur: CurrentUser = Depends(require(Perm.LLM_SUPERVISE))):
    if body.mode == "AUTONOMOUS" and not body.confirm:
        raise HTTPException(428, "Bật chế độ LLM tự động cần xác nhận (confirm=true)")
    rt = _rt(iid)
    prev = rt.llm.mode
    rt.llm.mode = body.mode
    if body.mode == "OFF":
        rt.llm.reset("LLM Supervisor đã tắt")
        rt.llm.pending = None
    audit(db, "SIGNAL_CONTROL", "LLM_MODE", f"{rt.cfg.name}: LLM Supervisor {prev} → {body.mode}",
          username=cur.username, role=cur.role, target=rt.cfg.code, ip=client_ip(request), intersection_id=iid)
    supervisor._publish(rt)
    return rt.llm.to_dict(time.time())


@router.post("/{iid}/run")
async def run_now(iid: int, cur: CurrentUser = Depends(require(Perm.LLM_SUPERVISE))):
    rt = _rt(iid)
    if not is_configured():
        raise HTTPException(503, "Chưa cấu hình GROQ_API_KEY")
    if rt.fsm.mode.value != "AUTO":
        raise HTTPException(409, f"Nút giao đang {rt.fsm.mode.value} — LLM Supervisor chỉ hoạt động ở chế độ AUTO")
    if rt.llm.pending:
        raise HTTPException(409, "Đang có đề xuất chờ duyệt")
    try:
        return await supervisor.run(rt, "MANUAL", by=cur.username)
    except LLMError as exc:
        raise HTTPException(409, str(exc)) from exc


@router.post("/{iid}/decisions/{did}/approve")
def approve(iid: int, did: int, request: Request, db: Session = Depends(get_db),
            cur: CurrentUser = Depends(require(Perm.LLM_SUPERVISE))):
    rt = _rt(iid)
    try:
        p = supervisor.approve(rt, did, cur.username)
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc
    audit(db, "SIGNAL_CONTROL", "LLM_APPROVE",
          f"{rt.cfg.name}: duyệt đề xuất LLM #{did} — {STRATEGIES[p['strategy']]}", username=cur.username,
          role=cur.role, target=rt.cfg.code, ip=client_ip(request), details=p, intersection_id=iid)
    return {"ok": True}


@router.post("/{iid}/decisions/{did}/reject")
def reject(iid: int, did: int, request: Request, db: Session = Depends(get_db),
           cur: CurrentUser = Depends(require(Perm.LLM_SUPERVISE))):
    rt = _rt(iid)
    try:
        supervisor.reject(rt, did, cur.username)
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc
    audit(db, "SIGNAL_CONTROL", "LLM_REJECT", f"{rt.cfg.name}: từ chối đề xuất LLM #{did}", username=cur.username,
          role=cur.role, target=rt.cfg.code, ip=client_ip(request), intersection_id=iid)
    return {"ok": True}


@router.post("/{iid}/reset")
def reset(iid: int, cur: CurrentUser = Depends(require(Perm.LLM_SUPERVISE))):
    rt = _rt(iid)
    rt.llm.reset(f"Đặt lại về cân bằng bởi {cur.username}")
    supervisor._publish(rt)
    audit(None, "SIGNAL_CONTROL", "LLM_RESET", f"{rt.cfg.name}: đặt lại chiến lược LLM về cân bằng",
          username=cur.username, role=cur.role, target=rt.cfg.code, intersection_id=iid)
    return {"ok": True}


@router.get("/decisions")
def decisions(intersection_id: int | None = None, status: str | None = None, page: int = Query(1, ge=1),
              page_size: int = Query(30, ge=1, le=200), db: Session = Depends(get_db),
              _: CurrentUser = Depends(require(Perm.STATS_VIEW))):
    q = db.query(LlmDecision)
    if intersection_id:
        q = q.filter(LlmDecision.intersection_id == intersection_id)
    if status:
        q = q.filter(LlmDecision.status == status)
    total = q.count()
    rows = q.order_by(LlmDecision.created_at.desc()).offset((page - 1) * page_size).limit(page_size).all()
    return {"items": [decision_out(r, with_context=True) for r in rows], "total": total, "page": page,
            "page_size": page_size}


# ------------------------------------------------------------------ trợ lý vận hành
class ChatMsg(BaseModel):
    role: Literal["user", "assistant"]
    content: str = Field(max_length=100_000)  # trả lời dài của trợ lý được gửi lại trong lịch sử


class ChatIn(BaseModel):
    messages: list[ChatMsg] = Field(min_length=1, max_length=40)
    intersection_id: int | None = None


@router.post("/assistant/chat")
async def assistant_chat(body: ChatIn, cur: CurrentUser = Depends(require(Perm.ASSISTANT_USE))):
    if not _assistant_ready():
        raise HTTPException(503, "Chưa cấu hình GROQ_API_KEY (hoặc STCS_ASSISTANT_BASE_URL) — trợ lý LLM đang tắt")
    try:
        return await assistant.run_chat(cur, [m.model_dump() for m in body.messages], body.intersection_id)
    except LLMError as exc:
        raise HTTPException(502, str(exc)) from exc


@router.post("/assistant/actions/{aid}/confirm")
def confirm(aid: str, cur: CurrentUser = Depends(require(Perm.ASSISTANT_USE))):
    try:
        return assistant.confirm_action(aid, cur)
    except PermissionError as exc:
        raise HTTPException(403, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc


@router.post("/assistant/actions/{aid}/cancel")
def cancel(aid: str, cur: CurrentUser = Depends(require(Perm.ASSISTANT_USE))):
    assistant.cancel_action(aid, cur)
    return {"ok": True}


class ReportIn(BaseModel):
    intersection_id: int
    hours: float = Field(24, ge=1, le=24 * 31)


@router.post("/report")
async def report(body: ReportIn, cur: CurrentUser = Depends(require(Perm.REPORT_AI))):
    if not is_configured():
        raise HTTPException(503, "Chưa cấu hình GROQ_API_KEY — báo cáo AI đang tắt")
    try:
        return await assistant.make_report(body.intersection_id, body.hours, cur)
    except ValueError as exc:
        raise HTTPException(404, str(exc)) from exc
    except LLMError as exc:
        raise HTTPException(502, str(exc)) from exc


# ------------------------------------------------------------------ streaming (SSE) — hiển thị từng chữ
def _sse(gen):
    async def body():
        async for ev in gen:
            yield f"data: {json.dumps(ev, ensure_ascii=False, default=str)}\n\n"

    return StreamingResponse(body(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


@router.post("/assistant/chat/stream")
async def assistant_chat_stream(body: ChatIn, cur: CurrentUser = Depends(require(Perm.ASSISTANT_USE))):
    if not _assistant_ready():
        raise HTTPException(503, "Chưa cấu hình GROQ_API_KEY (hoặc STCS_ASSISTANT_BASE_URL) — trợ lý LLM đang tắt")
    return _sse(assistant.run_chat_stream(cur, [m.model_dump() for m in body.messages], body.intersection_id))


@router.post("/report/stream")
async def report_stream(body: ReportIn, cur: CurrentUser = Depends(require(Perm.REPORT_AI))):
    if not is_configured():
        raise HTTPException(503, "Chưa cấu hình GROQ_API_KEY — báo cáo AI đang tắt")
    return _sse(assistant.make_report_stream(body.intersection_id, body.hours, cur))


# ------------------------------------------------------------------ đánh giá lượt chat (Data Flywheel cho Fine-tune)
class TurnFeedbackIn(BaseModel):
    rating: Literal[1, -1] | None = None
    note: str | None = Field(default=None, max_length=500)


@router.post("/assistant/turns/{turn_uid}/feedback")
def turn_feedback(turn_uid: str, body: TurnFeedbackIn, cur: CurrentUser = Depends(require(Perm.ASSISTANT_USE))):
    try:
        return assistant.rate_turn(turn_uid, cur, body.rating, body.note)
    except PermissionError as exc:
        raise HTTPException(403, str(exc)) from exc
    except KeyError as exc:
        raise HTTPException(404, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc


@router.get("/assistant/turns")
def list_assistant_turns(
    rating: int | None = None,
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
    db: Session = Depends(get_db),
    _: CurrentUser = Depends(require(Perm.AUDIT_VIEW)),
):
    q = db.query(AssistantTurn)
    if rating in (1, -1):
        q = q.filter(AssistantTurn.rating == rating)
    total = q.count()
    rows = q.order_by(AssistantTurn.created_at.desc()).offset((page - 1) * page_size).limit(page_size).all()
    pos = db.query(AssistantTurn).filter(AssistantTurn.rating == 1).count()
    neg = db.query(AssistantTurn).filter(AssistantTurn.rating == -1).count()
    return {
        "items": [
            {
                "id": r.id,
                "turn_id": r.turn_uid,
                "created_at": r.created_at.isoformat() if r.created_at else None,
                "username": r.username,
                "role": r.role,
                "intersection_id": r.intersection_id,
                "model": r.model,
                "user_message": r.user_message,
                "assistant_reply": r.assistant_reply,
                "tools": [t.get("tool") for t in (r.tool_calls_json or []) if isinstance(t, dict)],
                "rag_sources_count": len(r.rag_sources_json or []),
                "latency_ms": r.latency_ms,
                "rating": r.rating,
                "feedback_note": r.feedback_note,
                "reviewed": r.reviewed,
            }
            for r in rows
        ],
        "total": total,
        "positive_count": pos,
        "negative_count": neg,
        "page": page,
        "page_size": page_size,
    }


# ------------------------------------------------------------------ Kho tri thức RAG (Knowledge Base)
class KbSearchIn(BaseModel):
    query: str = Field(min_length=2, max_length=500)
    category: str | None = None
    top_k: int = Field(4, ge=1, le=10)


class KbDocIn(BaseModel):
    title: str = Field(min_length=3, max_length=200)
    category: str = Field(default="SOP")
    required_perm: str = Field(default="assistant:use")
    content: str = Field(min_length=20, max_length=100_000)
    slug: str | None = Field(default=None, max_length=120)


@router.get("/kb/documents")
def kb_list_docs(cur: CurrentUser = Depends(require(Perm.ASSISTANT_USE))):
    return {"stats": kb_stats(), "items": list_documents(cur)}


@router.post("/kb/search")
def kb_search_route(body: KbSearchIn, cur: CurrentUser = Depends(require(Perm.ASSISTANT_USE))):
    return {"items": search_knowledge(body.query, user=cur, category=body.category, top_k=body.top_k)}


@router.post("/kb/reindex")
def kb_reindex(request: Request, db: Session = Depends(get_db), cur: CurrentUser = Depends(require(Perm.CONFIG_MANAGE))):
    res = sync_knowledge_base(force=True)
    audit(db, "CONFIG", "KB_REINDEX", f"Đồng bộ lại Kho tri thức RAG ({res.get('documents', 0)} tài liệu, {res.get('chunks', 0)} đoạn)",
          username=cur.username, role=cur.role, ip=client_ip(request))
    return res


@router.post("/kb/documents")
def kb_create_doc(body: KbDocIn, request: Request, db: Session = Depends(get_db),
                  cur: CurrentUser = Depends(require(Perm.CONFIG_MANAGE))):
    cat = body.category.upper()
    if cat not in KB_CATEGORIES:
        raise HTTPException(400, f"Danh mục không hợp lệ: {body.category}")
    try:
        Perm(body.required_perm)
    except ValueError as exc:
        raise HTTPException(400, f"Quyền không hợp lệ: {body.required_perm}") from exc
    doc = upsert_custom_document(
        title=body.title,
        content=body.content,
        category=cat,
        required_perm=body.required_perm,
        slug=body.slug,
    )
    audit(db, "CONFIG", "KB_UPSERT", f"Cập nhật tài liệu RAG '{doc['title']}' ({doc['chunk_count']} đoạn)",
          username=cur.username, role=cur.role, target=doc["slug"], ip=client_ip(request))
    return doc


@router.delete("/kb/documents/{doc_id}")
def kb_remove_doc(doc_id: int, request: Request, db: Session = Depends(get_db),
                  cur: CurrentUser = Depends(require(Perm.CONFIG_MANAGE))):
    try:
        ok = delete_custom_document(doc_id)
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc
    if not ok:
        raise HTTPException(404, "Không tìm thấy tài liệu")
    audit(db, "CONFIG", "KB_DELETE", f"Xoá tài liệu tuỳ chỉnh RAG #{doc_id}",
          username=cur.username, role=cur.role, target=str(doc_id), ip=client_ip(request))
    return {"ok": True}
