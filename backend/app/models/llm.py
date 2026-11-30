from __future__ import annotations

from datetime import datetime

from sqlalchemy import JSON, Boolean, Float, ForeignKey, Integer, LargeBinary, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from app.db.session import Base
from app.models.base import UTCDateTime, utcnow


class LlmDecision(Base):
    """Nhật ký quyết định của LLM Supervisor (tầng 3) — phục vụ truy vết & giải thích (US16, NFR12)."""

    __tablename__ = "llm_decisions"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    intersection_id: Mapped[int] = mapped_column(ForeignKey("intersections.id", ondelete="CASCADE"), index=True)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow, index=True)
    trigger: Mapped[str] = mapped_column(String(24))          # PERIODIC | EVENT | MANUAL
    supervisor_mode: Mapped[str] = mapped_column(String(16))  # ADVISORY | AUTONOMOUS
    model: Mapped[str] = mapped_column(String(64))
    # APPLIED | PENDING | APPROVED | REJECTED | EXPIRED | INVALID | ERROR | SKIPPED
    status: Mapped[str] = mapped_column(String(16), index=True)
    strategy: Mapped[str | None] = mapped_column(String(32), nullable=True)
    weight_ns: Mapped[float | None] = mapped_column(Float, nullable=True)
    weight_ew: Mapped[float | None] = mapped_column(Float, nullable=True)
    duration_min: Mapped[float | None] = mapped_column(Float, nullable=True)
    reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    guard_notes: Mapped[str | None] = mapped_column(Text, nullable=True)  # ghi chú của lớp kiểm tra (clamp/từ chối)
    context: Mapped[dict] = mapped_column(JSON, default=dict)
    raw_output: Mapped[str | None] = mapped_column(Text, nullable=True)
    latency_ms: Mapped[float | None] = mapped_column(Float, nullable=True)
    decided_by: Mapped[str | None] = mapped_column(String(64), nullable=True)


class KnowledgeDocument(Base):
    """Tài liệu gốc trong Kho tri thức RAG (SOP, Kiến trúc, Quy chuẩn, Sự cố đã xử lý)."""

    __tablename__ = "kb_documents"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    slug: Mapped[str] = mapped_column(String(140), unique=True, index=True)
    title: Mapped[str] = mapped_column(String(255))
    # SOP | ARCHITECTURE | REGULATION | SPEC | OPERATIONS | INCIDENT | REPORT
    category: Mapped[str] = mapped_column(String(32), default="SOP", index=True)
    source_type: Mapped[str] = mapped_column(String(24), default="FILE")  # FILE | CUSTOM | INCIDENT | REPORT
    source_path: Mapped[str | None] = mapped_column(String(512), nullable=True)
    required_perm: Mapped[str] = mapped_column(String(32), default="assistant:use")
    intersection_id: Mapped[int | None] = mapped_column(
        ForeignKey("intersections.id", ondelete="SET NULL"), nullable=True, index=True
    )
    content: Mapped[str] = mapped_column(Text, default="")
    content_hash: Mapped[str] = mapped_column(String(64), default="")
    chunk_count: Mapped[int] = mapped_column(Integer, default=0)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, index=True)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow, onupdate=utcnow)


class KnowledgeChunk(Base):
    """Đoạn văn bản đã chia nhỏ kèm vector nhúng phục vụ Hybrid RAG (FTS5 + Cosine + Rerank)."""

    __tablename__ = "kb_chunks"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    document_id: Mapped[int] = mapped_column(ForeignKey("kb_documents.id", ondelete="CASCADE"), index=True)
    chunk_index: Mapped[int] = mapped_column(Integer)
    heading: Mapped[str] = mapped_column(String(512), default="")
    content: Mapped[str] = mapped_column(Text)
    norm_content: Mapped[str] = mapped_column(Text, default="")
    token_count: Mapped[int] = mapped_column(Integer, default=0)
    embedding: Mapped[bytes | None] = mapped_column(LargeBinary, nullable=True)
    embedding_dim: Mapped[int] = mapped_column(Integer, default=0)
    embedding_backend: Mapped[str] = mapped_column(String(64), default="")


class AssistantTurn(Base):
    """Nhật ký hội thoại của Chatbox Trợ lý kèm đánh giá người dùng — phục vụ Fine-tuning (SFT/QLoRA)."""

    __tablename__ = "assistant_turns"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    turn_uid: Mapped[str] = mapped_column(String(32), unique=True, index=True)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow, index=True)
    username: Mapped[str] = mapped_column(String(64), index=True)
    role: Mapped[str] = mapped_column(String(24))
    intersection_id: Mapped[int | None] = mapped_column(
        ForeignKey("intersections.id", ondelete="SET NULL"), nullable=True, index=True
    )
    model: Mapped[str] = mapped_column(String(80), default="")
    user_message: Mapped[str] = mapped_column(Text)
    assistant_reply: Mapped[str] = mapped_column(Text)
    messages_json: Mapped[list] = mapped_column(JSON, default=list)
    tool_calls_json: Mapped[list] = mapped_column(JSON, default=list)
    rag_sources_json: Mapped[list] = mapped_column(JSON, default=list)
    actions_json: Mapped[list] = mapped_column(JSON, default=list)
    latency_ms: Mapped[float | None] = mapped_column(Float, nullable=True)
    rating: Mapped[int | None] = mapped_column(Integer, nullable=True, index=True)  # +1 (tốt) | -1 (chưa tốt)
    feedback_note: Mapped[str | None] = mapped_column(Text, nullable=True)
    reviewed: Mapped[bool] = mapped_column(Boolean, default=False, index=True)
