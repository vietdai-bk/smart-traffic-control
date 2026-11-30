"""Kho tri thức & Truy hồi 2 tầng (2-Stage Hybrid RAG: SQLite FTS5 BM25 + Vector Cosine → Reranker).

Đặc điểm:
  * Đồng bộ tăng dần theo mã băm SHA-256 từ:
      1) Tài liệu gốc dự án (`README.md`, `ARCHITECTURE.md`, đặc tả `.docx`)
      2) Bộ SOP & Quy chuẩn trong `backend/knowledge/*.md`
      3) Biên bản sự cố thiết bị đã khắc phục (`DeviceIncident` trạng thái `RESOLVED`)
      4) Tài liệu tuỳ chỉnh do Quản trị viên thêm qua giao diện/API
  * Kiểm soát quyền truy cập theo từng tài liệu (`required_perm`) dựa trên `CurrentUser`.
"""
from __future__ import annotations

import hashlib
import logging
import re
from pathlib import Path
from typing import Any

import numpy as np
from sqlalchemy import text as sql_text
from sqlalchemy.orm import Session

from app.core.config import BASE_DIR, settings
from app.core.deps import CurrentUser
from app.core.rbac import Perm
from app.db.session import engine, session_scope
from app.models.alert import DeviceIncident
from app.models.llm import KnowledgeChunk, KnowledgeDocument
from app.rag.chunker import chunk_markdown, extract_docx_markdown, parse_frontmatter, strip_accents_vi, tokenize_words
from app.rag.embedder import embedder

log = logging.getLogger("stcs.rag")

CATEGORIES = {
    "SOP": "Quy trình vận hành chuẩn (SOP)",
    "ARCHITECTURE": "Kiến trúc & Thuật toán",
    "REGULATION": "Quy chuẩn & An toàn giao thông",
    "SPEC": "Đặc tả yêu cầu hệ thống",
    "OPERATIONS": "Hướng dẫn vận hành & Ca trực",
    "INCIDENT": "Lịch sử xử lý sự cố",
}

_TECH_TERMS = (
    "failsafe", "flashing_yellow", "all_red", "yellow_clearance", "scheduled", "min_green", "max_green",
    "webster", "interlock", "advisory", "autonomous", "qcvn", "hold_phase", "extend_green", "next_phase",
    "set_axis_priority", "pcu", "roi", "rtsp", "mjpeg", "428",
)


def _slugify(value: str) -> str:
    s = strip_accents_vi(value)
    s = re.sub(r"[^a-z0-9]+", "-", s).strip("-")
    return (s or "doc")[:120]


def _sha256(content: str, extra: str = "") -> str:
    return hashlib.sha256(f"{extra}::{content}".encode("utf-8")).hexdigest()


def ensure_fts_table() -> None:
    """Khởi tạo bảng ảo FTS5 trên SQLite nếu chưa tồn tại."""
    if not settings.database_url.startswith("sqlite"):
        return
    with engine.begin() as conn:
        conn.execute(
            sql_text(
                "CREATE VIRTUAL TABLE IF NOT EXISTS kb_chunks_fts USING fts5("
                "chunk_id UNINDEXED, doc_id UNINDEXED, title, heading, content, norm_content, "
                "tokenize='unicode61')"
            )
        )


def _upsert_doc_and_chunks(
    db: Session,
    *,
    slug: str,
    title: str,
    category: str,
    source_type: str,
    source_path: str | None,
    required_perm: str,
    content: str,
    intersection_id: int | None = None,
    force: bool = False,
) -> bool:
    """Cập nhật 1 tài liệu và toàn bộ chunks + FTS5 nếu nội dung hoặc backend nhúng thay đổi."""
    content = content.strip()
    if not content:
        return False
    backend = embedder.backend_name
    digest = _sha256(content, f"{title}|{category}|{required_perm}|{backend}")

    doc = db.query(KnowledgeDocument).filter(KnowledgeDocument.slug == slug).one_or_none()
    if doc is not None and not force and doc.content_hash == digest and doc.chunk_count > 0:
        return False

    specs = chunk_markdown(content, title)
    if not specs:
        return False
    embed_inputs = [f"{title} — {c.heading}\n{c.content}" for c in specs]
    vecs, used_backend = embedder.embed_texts(embed_inputs)
    digest = _sha256(content, f"{title}|{category}|{required_perm}|{used_backend}")

    if doc is None:
        doc = KnowledgeDocument(slug=slug, title=title)
        db.add(doc)
        db.flush()
    else:
        if settings.database_url.startswith("sqlite"):
            db.execute(sql_text("DELETE FROM kb_chunks_fts WHERE doc_id = :did"), {"did": doc.id})
        db.query(KnowledgeChunk).filter(KnowledgeChunk.document_id == doc.id).delete(synchronize_session=False)

    doc.title = title
    doc.category = category if category in CATEGORIES else "SOP"
    doc.source_type = source_type
    doc.source_path = source_path
    doc.required_perm = required_perm
    doc.intersection_id = intersection_id
    doc.content = content
    doc.content_hash = digest
    doc.chunk_count = len(specs)
    doc.is_active = True
    db.flush()

    for spec, vec in zip(specs, vecs):
        arr = np.asarray(vec, dtype=np.float32)
        chunk = KnowledgeChunk(
            document_id=doc.id,
            chunk_index=spec.index,
            heading=spec.heading,
            content=spec.content,
            norm_content=spec.norm_content,
            token_count=spec.token_count,
            embedding=arr.tobytes(),
            embedding_dim=int(arr.shape[0]),
            embedding_backend=used_backend,
        )
        db.add(chunk)
        db.flush()
        if settings.database_url.startswith("sqlite"):
            db.execute(
                sql_text(
                    "INSERT INTO kb_chunks_fts(chunk_id, doc_id, title, heading, content, norm_content) "
                    "VALUES (:cid, :did, :title, :heading, :content, :norm)"
                ),
                {
                    "cid": chunk.id,
                    "did": doc.id,
                    "title": title,
                    "heading": spec.heading,
                    "content": spec.content,
                    "norm": spec.norm_content,
                },
            )
    return True


def _builtin_sources() -> list[dict[str, Any]]:
    project_root = BASE_DIR.parent
    items: list[dict[str, Any]] = []

    # 1. Tài liệu cốt lõi của dự án
    arch = project_root / "ARCHITECTURE.md"
    if arch.is_file():
        items.append({
            "slug": "project-architecture",
            "title": "Kiến trúc kỹ thuật hệ thống STCS (ARCHITECTURE.md)",
            "category": "ARCHITECTURE",
            "source_type": "FILE",
            "source_path": "ARCHITECTURE.md",
            "required_perm": Perm.CONFIG_VIEW.value,
            "content": arch.read_text(encoding="utf-8"),
        })
    readme = project_root / "README.md"
    if readme.is_file():
        items.append({
            "slug": "project-readme",
            "title": "Hướng dẫn cài đặt & Vận hành STCS (README.md)",
            "category": "OPERATIONS",
            "source_type": "FILE",
            "source_path": "README.md",
            "required_perm": Perm.ASSISTANT_USE.value,
            "content": readme.read_text(encoding="utf-8"),
        })
    docx_spec = project_root / "yeu_cau_phan_mem_dieu_khien_giao_thong_tich_hop_camera.docx"
    if docx_spec.is_file():
        md_spec = extract_docx_markdown(docx_spec)
        if md_spec:
            items.append({
                "slug": "project-srs-docx",
                "title": "Đặc tả yêu cầu phần mềm điều khiển giao thông tích hợp camera",
                "category": "SPEC",
                "source_type": "FILE",
                "source_path": docx_spec.name,
                "required_perm": Perm.ASSISTANT_USE.value,
                "content": md_spec,
            })

    # 2. Thư mục SOP & Quy chuẩn (backend/knowledge/*.md)
    kb_dir: Path = settings.knowledge_dir
    if kb_dir.is_dir():
        for md_file in sorted(kb_dir.glob("*.md")):
            raw = md_file.read_text(encoding="utf-8")
            meta, body = parse_frontmatter(raw)
            items.append({
                "slug": f"kb-{md_file.stem}",
                "title": meta.get("title") or md_file.stem.replace("_", " "),
                "category": (meta.get("category") or "SOP").upper(),
                "source_type": "FILE",
                "source_path": f"backend/knowledge/{md_file.name}",
                "required_perm": meta.get("required_perm") or Perm.ASSISTANT_USE.value,
                "content": body,
            })
    return items


def sync_knowledge_base(*, force: bool = False) -> dict[str, Any]:
    """Đồng bộ toàn bộ tài liệu tĩnh và biên bản sự cố đã xử lý vào Kho tri thức RAG."""
    if not settings.rag_enabled:
        return {"enabled": False, "updated_docs": 0, "documents": 0, "chunks": 0}
    ensure_fts_table()
    updated = 0
    with session_scope() as db:
        for src in _builtin_sources():
            if _upsert_doc_and_chunks(db, force=force, **src):
                updated += 1

        # Đồng bộ các biên bản khắc phục sự cố thiết bị đã đóng (RESOLVED) làm ký ức vận hành
        resolved_inc = (
            db.query(DeviceIncident)
            .filter(DeviceIncident.status == "RESOLVED", DeviceIncident.resolution_note.isnot(None))
            .order_by(DeviceIncident.started_at.desc())
            .limit(50)
            .all()
        )
        if resolved_inc:
            lines = ["# Hồ sơ các sự cố thiết bị đã khắc phục gần đây\n"]
            for inc in resolved_inc:
                ts = inc.started_at.strftime("%d/%m/%Y %H:%M") if inc.started_at else ""
                lines.append(
                    f"## Sự cố #{inc.id} — {inc.device_code} ({inc.device_type} · {inc.incident_type})\n"
                    f"- Thời điểm: {ts} · Nút giao ID: {inc.intersection_id} · Mức độ: {inc.severity}\n"
                    f"- Hiện tượng: {inc.message}\n"
                    f"- Biện pháp khắc phục ({inc.resolved_by or 'hệ thống'}): {inc.resolution_note}\n"
                )
            if _upsert_doc_and_chunks(
                db,
                slug="operational-resolved-incidents",
                title="Biên bản khắc phục sự cố thiết bị thực tế",
                category="INCIDENT",
                source_type="INCIDENT",
                source_path="database:device_incidents",
                required_perm=Perm.ALERTS_VIEW.value,
                content="\n".join(lines),
                force=force,
            ):
                updated += 1

        # Rebuild lại FTS5 nếu bảng FTS đang trống (vd: mở DB cũ)
        if settings.database_url.startswith("sqlite"):
            fts_cnt = db.execute(sql_text("SELECT COUNT(*) FROM kb_chunks_fts")).scalar() or 0
            chunk_cnt = db.query(KnowledgeChunk).count()
            if chunk_cnt > 0 and fts_cnt != chunk_cnt:
                db.execute(sql_text("DELETE FROM kb_chunks_fts"))
                rows = (
                    db.query(KnowledgeChunk, KnowledgeDocument.title)
                    .join(KnowledgeDocument, KnowledgeDocument.id == KnowledgeChunk.document_id)
                    .filter(KnowledgeDocument.is_active.is_(True))
                    .all()
                )
                for ch, doc_title in rows:
                    db.execute(
                        sql_text(
                            "INSERT INTO kb_chunks_fts(chunk_id, doc_id, title, heading, content, norm_content) "
                            "VALUES (:cid, :did, :title, :heading, :content, :norm)"
                        ),
                        {
                            "cid": ch.id,
                            "did": ch.document_id,
                            "title": doc_title,
                            "heading": ch.heading,
                            "content": ch.content,
                            "norm": ch.norm_content,
                        },
                    )

    info = kb_stats()
    info["updated_docs"] = updated
    return info


def kb_stats() -> dict[str, Any]:
    if not settings.rag_enabled:
        return {"enabled": False, "documents": 0, "chunks": 0, "embedding_backend": "disabled"}
    with session_scope() as db:
        docs = db.query(KnowledgeDocument).filter(KnowledgeDocument.is_active.is_(True)).count()
        chunks = (
            db.query(KnowledgeChunk)
            .join(KnowledgeDocument, KnowledgeDocument.id == KnowledgeChunk.document_id)
            .filter(KnowledgeDocument.is_active.is_(True))
            .count()
        )
    return {
        "enabled": True,
        "documents": docs,
        "chunks": chunks,
        "embedding_backend": embedder.backend_name,
        "categories": [{"id": k, "label": v} for k, v in CATEGORIES.items()],
    }


def _user_can_read(user: CurrentUser | None, perm_str: str) -> bool:
    if user is None:
        return True
    try:
        return user.can(Perm(perm_str))
    except ValueError:
        return True


def list_documents(user: CurrentUser | None = None) -> list[dict[str, Any]]:
    with session_scope() as db:
        rows = (
            db.query(KnowledgeDocument)
            .filter(KnowledgeDocument.is_active.is_(True))
            .order_by(KnowledgeDocument.source_type, KnowledgeDocument.category, KnowledgeDocument.title)
            .all()
        )
        out = []
        for d in rows:
            if not _user_can_read(user, d.required_perm):
                continue
            out.append({
                "id": d.id,
                "slug": d.slug,
                "title": d.title,
                "category": d.category,
                "category_label": CATEGORIES.get(d.category, d.category),
                "source_type": d.source_type,
                "source_path": d.source_path,
                "required_perm": d.required_perm,
                "chunk_count": d.chunk_count,
                "updated_at": d.updated_at.isoformat() if d.updated_at else None,
            })
        return out


def upsert_custom_document(
    *,
    title: str,
    content: str,
    category: str = "SOP",
    required_perm: str = "assistant:use",
    slug: str | None = None,
) -> dict[str, Any]:
    ensure_fts_table()
    doc_slug = slug or f"custom-{_slugify(title)}"
    with session_scope() as db:
        _upsert_doc_and_chunks(
            db,
            slug=doc_slug,
            title=title.strip(),
            category=category.upper(),
            source_type="CUSTOM",
            source_path="custom:admin",
            required_perm=required_perm,
            content=content,
            force=True,
        )
        doc = db.query(KnowledgeDocument).filter(KnowledgeDocument.slug == doc_slug).one()
        return {
            "id": doc.id,
            "slug": doc.slug,
            "title": doc.title,
            "category": doc.category,
            "chunk_count": doc.chunk_count,
        }


def delete_custom_document(doc_id: int) -> bool:
    ensure_fts_table()
    with session_scope() as db:
        doc = db.query(KnowledgeDocument).filter(KnowledgeDocument.id == doc_id).one_or_none()
        if doc is None:
            return False
        if doc.source_type != "CUSTOM":
            raise ValueError("Chỉ được xoá tài liệu tuỳ chỉnh (CUSTOM); tài liệu gốc hệ thống được bảo vệ")
        if settings.database_url.startswith("sqlite"):
            db.execute(sql_text("DELETE FROM kb_chunks_fts WHERE doc_id = :did"), {"did": doc.id})
        db.delete(doc)
        return True


def _fts5_candidates(db: Session, query: str, allowed_doc_ids: set[int], limit: int = 20) -> list[int]:
    if not settings.database_url.startswith("sqlite") or not allowed_doc_ids:
        return []
    raw_terms = [t for t in tokenize_words(query) if len(t) >= 2][:12]
    norm_terms = [t for t in tokenize_words(strip_accents_vi(query)) if len(t) >= 2][:12]
    all_terms = list(dict.fromkeys(raw_terms + norm_terms))
    if not all_terms:
        return []
    safe_terms = [re.sub(r'[^0-9a-zA-ZÀ-ỹ_]', "", t) for t in all_terms]
    safe_terms = [f'"{t}"' for t in safe_terms if len(t) >= 2]
    if not safe_terms:
        return []
    match_expr = " OR ".join(safe_terms)
    try:
        rows = db.execute(
            sql_text(
                "SELECT chunk_id, bm25(kb_chunks_fts, 0.0, 0.0, 3.0, 2.5, 1.2, 1.0) AS rank_score "
                "FROM kb_chunks_fts WHERE kb_chunks_fts MATCH :q ORDER BY rank_score LIMIT :lim"
            ),
            {"q": match_expr, "lim": limit * 2},
        ).fetchall()
    except Exception:
        return []
    # Lưu ý: bm25() của SQLite FTS5 càng âm là càng khớp -> ORDER BY rank_score tăng dần đã xếp đúng nhất lên đầu
    chunk_ids: list[int] = []
    for cid, _ in rows:
        chunk_ids.append(int(cid))
        if len(chunk_ids) >= limit:
            break
    return chunk_ids


def _rerank_score(
    query: str,
    q_norm: str,
    q_raw_tokens: set[str],
    q_norm_tokens: set[str],
    q_bigrams: set[str],
    *,
    doc_title: str,
    heading: str,
    content: str,
    norm_content: str,
    rrf_score: float,
    cosine_score: float,
) -> float:
    """Tầng 2 (Cross-Feature Reranker): chấm độ khớp chính xác cụm từ, tiêu đề và thuật ngữ kỹ thuật."""
    c_raw_low = f"{doc_title} {heading} {content}".lower()
    head_norm = strip_accents_vi(f"{doc_title} {heading}")

    # 1. Tỷ lệ phủ từ khoá có dấu và không dấu
    raw_cov = sum(1 for t in q_raw_tokens if t in c_raw_low) / max(len(q_raw_tokens), 1)
    norm_cov = sum(1 for t in q_norm_tokens if t in norm_content) / max(len(q_norm_tokens), 1)
    bigram_cov = sum(1 for bg in q_bigrams if bg in norm_content) / max(len(q_bigrams), 1) if q_bigrams else 0.0

    # 2. Khớp trực tiếp trên tiêu đề mục / tên tài liệu
    head_hits = sum(1 for t in q_norm_tokens if len(t) >= 3 and t in head_norm) / max(len(q_norm_tokens), 1)

    # 3. Khớp thuật ngữ chuyên ngành / mã trạng thái (FAILSAFE, SCHEDULED, QCVN, ALL_RED, ...)
    tech_bonus = 0.0
    for term in _TECH_TERMS:
        if term in q_norm and term in norm_content:
            tech_bonus += 0.12

    # 4. Khớp nguyên cụm câu hỏi ngắn
    exact_bonus = 0.15 if (len(q_norm) >= 8 and q_norm in norm_content) else 0.0

    score = (
        0.30 * min(rrf_score * 32.0, 1.0)
        + 0.22 * max(cosine_score, 0.0)
        + 0.18 * raw_cov
        + 0.12 * norm_cov
        + 0.10 * bigram_cov
        + 0.08 * head_hits
        + min(tech_bonus + exact_bonus, 0.25)
    )
    return round(min(score, 0.99), 4)


def search_knowledge(
    query: str,
    *,
    user: CurrentUser | None = None,
    category: str | None = None,
    top_k: int | None = None,
    min_score: float = 0.16,
) -> list[dict[str, Any]]:
    """Truy hồi Hybrid RAG 2 giai đoạn (FTS5 BM25 + Vector Cosine → RRF → Reranker), có lọc quyền RBAC."""
    query = (query or "").strip()
    if not query or not settings.rag_enabled:
        return []
    k = min(max(int(top_k or settings.rag_top_k), 1), 10)
    cat = (category or "").strip().upper()
    if cat in ("", "ALL", "*"):
        cat = ""

    ensure_fts_table()
    q_vec, q_backend = embedder.embed_query(query)
    q_norm = strip_accents_vi(query)
    q_raw_tokens = {t for t in tokenize_words(query) if len(t) >= 2}
    q_norm_words = [t for t in tokenize_words(q_norm) if len(t) >= 2]
    q_norm_tokens = set(q_norm_words)
    q_bigrams = {f"{q_norm_words[i]} {q_norm_words[i + 1]}" for i in range(len(q_norm_words) - 1)}

    with session_scope() as db:
        empty_kb = db.query(KnowledgeDocument.id).first() is None
    if empty_kb and settings.rag_auto_index:
        sync_knowledge_base()

    with session_scope() as db:
        doc_q = db.query(KnowledgeDocument).filter(KnowledgeDocument.is_active.is_(True))
        if cat:
            doc_q = doc_q.filter(KnowledgeDocument.category == cat)
        docs = [d for d in doc_q.all() if _user_can_read(user, d.required_perm)]
        if not docs:
            return []
        doc_map = {d.id: d for d in docs}
        allowed_ids = set(doc_map)

        chunks = db.query(KnowledgeChunk).filter(KnowledgeChunk.document_id.in_(allowed_ids)).all()
        if not chunks:
            return []
        chunk_map = {c.id: c for c in chunks}

        # --- Stage 1A: SQLite FTS5 BM25 ---
        fts_ids = [cid for cid in _fts5_candidates(db, query, allowed_ids, limit=24) if cid in chunk_map]

        # --- Stage 1B: Vector Cosine Similarity ---
        cos_scores: dict[int, float] = {}
        compatible = [
            c for c in chunks
            if c.embedding and c.embedding_dim == int(q_vec.shape[0]) and c.embedding_backend == q_backend
        ]
        if compatible:
            mat = np.vstack([np.frombuffer(c.embedding, dtype=np.float32) for c in compatible])
            sims = mat @ q_vec
            order = np.argsort(-sims)[:24]
            vec_ids = [compatible[int(i)].id for i in order if float(sims[int(i)]) > 0.02]
            for i in range(len(compatible)):
                cos_scores[compatible[i].id] = float(sims[i])
        else:
            vec_ids = []

        # --- Reciprocal Rank Fusion (RRF) ---
        rrf: dict[int, float] = {}
        rrf_k = 40.0
        for rank, cid in enumerate(fts_ids):
            rrf[cid] = rrf.get(cid, 0.0) + 1.15 / (rrf_k + rank + 1)
        for rank, cid in enumerate(vec_ids):
            rrf[cid] = rrf.get(cid, 0.0) + 1.0 / (rrf_k + rank + 1)

        if not rrf:
            return []

        shortlist = sorted(rrf.items(), key=lambda kv: kv[1], reverse=True)[:16]

        # --- Stage 2: Cross-Feature Reranker ---
        scored: list[tuple[float, KnowledgeChunk, KnowledgeDocument]] = []
        for cid, rrf_val in shortlist:
            ch = chunk_map[cid]
            doc = doc_map[ch.document_id]
            final_score = _rerank_score(
                query,
                q_norm,
                q_raw_tokens,
                q_norm_tokens,
                q_bigrams,
                doc_title=doc.title,
                heading=ch.heading,
                content=ch.content,
                norm_content=ch.norm_content,
                rrf_score=rrf_val,
                cosine_score=cos_scores.get(cid, 0.0),
            )
            if final_score >= min_score:
                scored.append((final_score, ch, doc))

        scored.sort(key=lambda item: item[0], reverse=True)

        # Tránh trả về quá nhiều đoạn trùng một mục trong cùng một tài liệu (tối đa 2 chunks / tài liệu)
        per_doc: dict[int, int] = {}
        results: list[dict[str, Any]] = []
        for score, ch, doc in scored:
            if per_doc.get(doc.id, 0) >= 2:
                continue
            per_doc[doc.id] = per_doc.get(doc.id, 0) + 1
            results.append({
                "chunk_id": ch.id,
                "doc_id": doc.id,
                "slug": doc.slug,
                "title": doc.title,
                "section": ch.heading,
                "category": doc.category,
                "category_label": CATEGORIES.get(doc.category, doc.category),
                "source_path": doc.source_path,
                "score": score,
                "content": ch.content,
            })
            if len(results) >= k:
                break
        return results
