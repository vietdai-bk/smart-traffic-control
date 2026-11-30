"""Bộ tạo Vector nhúng (Embedding Engine) đa chế độ cho Hybrid RAG:

1. Endpoint tương thích OpenAI / Ollama (`/v1/embeddings`, vd: `bge-m3`, `nomic-embed-text`) nếu cấu hình `STCS_EMBEDDING_BASE_URL`.
2. Bộ Vector hoá ngữ nghĩa tiếng Việt & thuật ngữ kỹ thuật nội bộ (`builtin-vn-hybrid-384`) chạy bằng `numpy` (< 1 ms, không cần mạng):
   - Kết hợp từ đơn có dấu, từ đơn bỏ dấu, cụm từ đôi (bigrams), subword n-grams (chịu lỗi gõ / viết tắt)
     và ánh xạ đồng nghĩa chuyên ngành giao thông STCS, dùng Signed Feature Hashing + chuẩn hoá L2.
"""
from __future__ import annotations

import hashlib
import logging
import math
from collections import Counter

import httpx
import numpy as np

from app.core.config import settings
from app.rag.chunker import strip_accents_vi, tokenize_words

log = logging.getLogger("stcs.rag")

DEFAULT_DIM = 384

# Từ điển mở rộng đồng nghĩa chuyên ngành STCS để thu hẹp khoảng cách từ vựng Việt – Anh
_DOMAIN_SYNONYMS: dict[str, tuple[str, ...]] = {
    "failsafe": ("an_toan_khi_loi", "che_do_an_toan", "chot_loi", "khoi_phuc"),
    "an toan": ("failsafe", "interlock", "bo_khoa_an_toan"),
    "bo khoa": ("interlock", "safety_interlock", "xung_dot"),
    "interlock": ("bo_khoa_an_toan", "ma_tran_xung_dot"),
    "chop vang": ("flashing_yellow", "nhay_vang", "den_vang_nhap_nhay"),
    "nhay vang": ("flashing_yellow", "chop_vang"),
    "flashing_yellow": ("chop_vang", "nhay_vang"),
    "toan do": ("all_red", "all_red_clearance", "giai_phong_nut"),
    "all_red": ("toan_do", "giai_phong_nut"),
    "xep lich": ("scheduled", "min_green", "xanh_toi_thieu"),
    "scheduled": ("xep_lich", "min_green", "xanh_toi_thieu"),
    "mat ket noi": ("offline", "mat_tin_hieu", "heartbeat", "timeout"),
    "mat tin hieu": ("offline", "mat_ket_noi", "camera_offline"),
    "offline": ("mat_ket_noi", "mat_tin_hieu"),
    "chu ky": ("cycle", "webster", "thoi_gian_xanh"),
    "webster": ("chu_ky_toi_uu", "adaptive", "thich_ung", "pcu"),
    "hang doi": ("queue", "chieu_dai_hang_cho", "un_tac"),
    "mat do": ("density", "occupancy", "chiem_dung", "un_tac"),
    "phan quyen": ("rbac", "vai_tro", "admin", "operator", "manager", "viewer"),
    "rbac": ("phan_quyen", "vai_tro", "quyen_han"),
    "quy chuan": ("qcvn", "qcvn_41", "luat_giao_thong", "tin_hieu_den"),
    "qcvn": ("quy_chuan", "qcvn_41", "tin_hieu_den"),
    "khan cap": ("xe_uu_tien", "cuu_thuong", "cuu_hoa", "giu_xanh", "hold_phase"),
}


def _hash_idx_sign(feature: str, dim: int = DEFAULT_DIM) -> tuple[int, float]:
    digest = hashlib.blake2b(feature.encode("utf-8"), digest_size=8).digest()
    val = int.from_bytes(digest, "little")
    idx = val % dim
    sign = 1.0 if ((val >> 32) & 1) == 0 else -1.0
    return idx, sign


def _builtin_embed_one(text: str, dim: int = DEFAULT_DIM) -> np.ndarray:
    vec = np.zeros(dim, dtype=np.float32)
    if not text.strip():
        return vec

    raw_words = tokenize_words(text)
    norm_text = strip_accents_vi(text)
    norm_words = tokenize_words(norm_text)

    feats: Counter[str] = Counter()
    # 1. Từ đơn có dấu (trọng số cao cho nghĩa chính xác tiếng Việt)
    for w in raw_words:
        if len(w) >= 2:
            feats[f"w:{w}"] += 2
    # 2. Từ đơn không dấu + subword 4-grams cho từ dài/mã kỹ thuật
    for w in norm_words:
        if len(w) >= 2:
            feats[f"n:{w}"] += 2
        if len(w) >= 4:
            padded = f"<{w}>"
            for i in range(len(padded) - 3):
                feats[f"g:{padded[i:i + 4]}"] += 1
    # 3. Cụm từ đôi (bigrams không dấu) giữ ngữ nghĩa ghép tiếng Việt ("toan do", "chop vang", "mat tin", ...)
    for i in range(len(norm_words) - 1):
        feats[f"b:{norm_words[i]}_{norm_words[i + 1]}"] += 3
    # 4. Mở rộng đồng nghĩa chuyên ngành
    for key, syns in _DOMAIN_SYNONYMS.items():
        if key in norm_text:
            for s in syns:
                feats[f"syn:{s}"] += 3

    for feat, count in feats.items():
        idx, sign = _hash_idx_sign(feat, dim)
        weight = 1.0 + math.log(count)
        vec[idx] += sign * weight

    norm = float(np.linalg.norm(vec))
    if norm > 1e-8:
        vec /= norm
    return vec


class Embedder:
    """Quản lý tạo vector nhúng cho danh sách văn bản, tự động fallback an toàn."""

    @property
    def backend_name(self) -> str:
        if settings.embedding_base_url and settings.embedding_model:
            return f"api:{settings.embedding_model}"
        return f"builtin-vn-hybrid-{DEFAULT_DIM}"

    def embed_texts(self, texts: list[str]) -> tuple[list[np.ndarray], str]:
        if not texts:
            return [], self.backend_name
        if settings.embedding_base_url and settings.embedding_model:
            try:
                return self._embed_via_api(texts), f"api:{settings.embedding_model}"
            except Exception as exc:  # pragma: no cover - fallback khi server embedding tắt
                log.warning("Không gọi được embedding API (%s), chuyển sang vector nội bộ.", exc)
        return [_builtin_embed_one(t) for t in texts], f"builtin-vn-hybrid-{DEFAULT_DIM}"

    def embed_query(self, query: str) -> tuple[np.ndarray, str]:
        vecs, backend = self.embed_texts([query])
        return vecs[0], backend

    def _embed_via_api(self, texts: list[str]) -> list[np.ndarray]:
        url = f"{settings.embedding_base_url.rstrip('/')}/embeddings"
        headers = {"Authorization": f"Bearer {settings.embedding_api_key}"} if settings.embedding_api_key else {}
        with httpx.Client(timeout=15.0) as client:
            res = client.post(url, headers=headers, json={"model": settings.embedding_model, "input": texts})
            res.raise_for_status()
            data = res.json()["data"]
        out: list[np.ndarray] = []
        for item in sorted(data, key=lambda x: x["index"]):
            arr = np.asarray(item["embedding"], dtype=np.float32)
            n = float(np.linalg.norm(arr))
            if n > 1e-8:
                arr = arr / n
            out.append(arr)
        return out


embedder = Embedder()
