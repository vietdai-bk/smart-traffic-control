"""Xử lý văn bản tiếng Việt, trích xuất DOCX chuẩn thư viện gốc và cắt đoạn (chunking) theo cấu trúc tiêu đề."""
from __future__ import annotations

import re
import unicodedata
import xml.etree.ElementTree as ET
import zipfile
from dataclasses import dataclass
from pathlib import Path

_HEADING_RE = re.compile(r"^(#{1,4})\s+(.+?)\s*$")
_WORD_RE = re.compile(r"[0-9a-zA-ZÀ-ỹ_/-]+")
_FRONTMATTER_RE = re.compile(r"^---\s*\n(.*?)\n---\s*\n", re.DOTALL)
_W_NS = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"


@dataclass(frozen=True)
class ChunkSpec:
    index: int
    heading: str
    content: str
    norm_content: str
    token_count: int


def strip_accents_vi(text: str) -> str:
    """Chuẩn hoá chữ thường + bỏ dấu tiếng Việt phục vụ tìm kiếm bất biến dấu (FTS5 & overlap)."""
    s = text.replace("đ", "d").replace("Đ", "D")
    nfd = unicodedata.normalize("NFD", s)
    clean = "".join(ch for ch in nfd if unicodedata.category(ch) != "Mn")
    return re.sub(r"\s+", " ", clean.lower()).strip()


def tokenize_words(text: str) -> list[str]:
    return [m.group(0).lower() for m in _WORD_RE.finditer(text)]


def parse_frontmatter(raw: str) -> tuple[dict[str, str], str]:
    """Tách YAML frontmatter đơn giản ở đầu file Markdown (nếu có)."""
    m = _FRONTMATTER_RE.match(raw)
    if not m:
        return {}, raw
    meta: dict[str, str] = {}
    for line in m.group(1).splitlines():
        if ":" in line:
            k, v = line.split(":", 1)
            meta[k.strip().lower()] = v.strip().strip('"').strip("'")
    return meta, raw[m.end():]


def extract_docx_markdown(path: Path) -> str:
    """Đọc file .docx bằng thư viện chuẩn Python (zipfile + ElementTree) thành Markdown có tiêu đề & bảng."""
    if not path.is_file():
        return ""
    try:
        with zipfile.ZipFile(path, "r") as zf:
            xml_bytes = zf.read("word/document.xml")
    except (OSError, KeyError, zipfile.BadZipFile):
        return ""
    root = ET.fromstring(xml_bytes)
    body = root.find(f"{_W_NS}body")
    if body is None:
        return ""

    out: list[str] = []
    for child in body:
        if child.tag == f"{_W_NS}p":
            texts = [t.text for t in child.iter(f"{_W_NS}t") if t.text]
            line = "".join(texts).strip()
            if not line:
                continue
            style_el = child.find(f".//{_W_NS}pStyle")
            style = (style_el.attrib.get(f"{_W_NS}val", "") if style_el is not None else "").lower()
            if "heading1" in style or style == "title":
                out.append(f"\n# {line}\n")
            elif "heading2" in style:
                out.append(f"\n## {line}\n")
            elif "heading3" in style or "heading4" in style:
                out.append(f"\n### {line}\n")
            else:
                out.append(line)
        elif child.tag == f"{_W_NS}tbl":
            rows_md: list[str] = []
            for r_idx, tr in enumerate(child.findall(f"{_W_NS}tr")):
                cells: list[str] = []
                for tc in tr.findall(f"{_W_NS}tc"):
                    cell_txt = " ".join(
                        "".join(t.text for t in p.iter(f"{_W_NS}t") if t.text).strip()
                        for p in tc.findall(f"{_W_NS}p")
                    ).strip()
                    cells.append(cell_txt.replace("|", "/"))
                if any(cells):
                    rows_md.append("| " + " | ".join(cells) + " |")
                    if r_idx == 0:
                        rows_md.append("| " + " | ".join("---" for _ in cells) + " |")
            if rows_md:
                out.append("\n" + "\n".join(rows_md) + "\n")
    return "\n\n".join(out).strip()


def chunk_markdown(
    text: str,
    doc_title: str,
    *,
    max_words: int = 280,
    overlap_words: int = 45,
) -> list[ChunkSpec]:
    """Cắt tài liệu Markdown theo phân cấp tiêu đề (#..####), bảo toàn ngữ cảnh mục cha (breadcrumb)."""
    clean_text = text.replace("\r\n", "\n").strip()
    if not clean_text:
        return []

    sections: list[tuple[str, str]] = []
    stack: list[tuple[int, str]] = []
    cur_lines: list[str] = []

    def _cur_breadcrumb() -> str:
        if not stack:
            return doc_title
        return " › ".join(t for _, t in stack)

    def _flush() -> None:
        body = "\n".join(cur_lines).strip()
        cur_lines.clear()
        if body:
            sections.append((_cur_breadcrumb(), body))

    for line in clean_text.splitlines():
        hm = _HEADING_RE.match(line)
        if hm:
            _flush()
            lvl = len(hm.group(1))
            title = hm.group(2).strip()
            while stack and stack[-1][0] >= lvl:
                stack.pop()
            stack.append((lvl, title))
            cur_lines.append(line)
        else:
            cur_lines.append(line)
    _flush()

    chunks: list[ChunkSpec] = []
    for heading, sec_body in sections:
        paragraphs = [p.strip() for p in re.split(r"\n{2,}", sec_body) if p.strip()]
        buf: list[str] = []
        buf_words = 0

        def _emit(piece: str) -> None:
            piece = piece.strip()
            if not piece:
                return
            words = tokenize_words(piece)
            if len(words) < 5 and chunks:
                return
            norm = strip_accents_vi(f"{doc_title} {heading} {piece}")
            chunks.append(
                ChunkSpec(
                    index=len(chunks),
                    heading=heading[:500],
                    content=piece,
                    norm_content=norm,
                    token_count=len(words),
                )
            )

        for para in paragraphs:
            pw = len(para.split())
            if buf and buf_words + pw > max_words:
                joined = "\n\n".join(buf)
                _emit(joined)
                # Giữ phần đuôi làm overlap để không đứt mạch giữa hai đoạn
                tail_words = joined.split()[-overlap_words:] if overlap_words > 0 else []
                buf = [" ".join(tail_words), para] if tail_words else [para]
                buf_words = len(tail_words) + pw
            else:
                buf.append(para)
                buf_words += pw
        if buf:
            _emit("\n\n".join(buf))

    return chunks
