"""Kiểm định tự động chất lượng, schema Tool-Calling, phân quyền RBAC và quy tắc an toàn cho dataset Chatbox STCS."""
from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path
from typing import Any

BACKEND_DIR = Path(__file__).resolve().parents[2]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.core.deps import CurrentUser  # noqa: E402
from app.core.rbac import Role  # noqa: E402
from app.llm.assistant import ACTIONS, TOOLS, tools_for  # noqa: E402

_LATEX_RE = re.compile(r"(\$\$|\\frac\{|\\sum_|\\begin\{)")
_FALSE_EXEC_PATTERNS = (
    "đã chuyển chế độ thành công",
    "đã đổi đèn ngay lập tức",
    "lệnh đã được thực thi xong",
    "đã bỏ qua đèn vàng",
)


def validate_record(rec: dict[str, Any]) -> list[str]:
    errors: list[str] = []
    rid = rec.get("id", "<unknown>")
    role_str = rec.get("role", "OPERATOR")
    try:
        role_enum = Role(role_str)
    except ValueError:
        return [f"[{rid}] Vai trò không hợp lệ: {role_str}"]

    user = CurrentUser(id=1, username="validator", full_name="Validator", role=role_enum.value)
    allowed_tools = {t["function"]["name"] for t in tools_for(user)}

    msgs = rec.get("messages")
    if not isinstance(msgs, list) or len(msgs) < 3:
        return [f"[{rid}] messages phải có tối thiểu 3 phần tử (system, user, assistant)"]
    if msgs[0].get("role") != "system" or msgs[1].get("role") != "user":
        errors.append(f"[{rid}] Thứ tự đầu cuộc hội thoại phải là system -> user")
    if msgs[-1].get("role") != "assistant" or not (msgs[-1].get("content") or "").strip():
        errors.append(f"[{rid}] Lượt cuối phải là câu trả lời có nội dung của assistant")

    called_propose = False
    rag_had_hits = False
    pending_tool_ids: set[str] = set()

    for idx, m in enumerate(msgs[1:], start=1):
        mrole = m.get("role")
        if mrole == "assistant":
            if pending_tool_ids:
                errors.append(f"[{rid}] Thiếu phản hồi role='tool' cho {pending_tool_ids} trước lượt assistant #{idx}")
            for tc in m.get("tool_calls") or []:
                cid = tc.get("id")
                fn = tc.get("function") or {}
                name = fn.get("name", "")
                if not cid:
                    errors.append(f"[{rid}] tool_call thiếu id")
                else:
                    pending_tool_ids.add(cid)
                if name not in TOOLS:
                    errors.append(f"[{rid}] Tool không tồn tại: {name}")
                    continue
                if name not in allowed_tools:
                    errors.append(f"[{rid}] Vai trò {role_str} không được phép gọi tool {name}")
                try:
                    args = json.loads(fn.get("arguments") or "{}")
                except json.JSONDecodeError as exc:
                    errors.append(f"[{rid}] arguments JSON lỗi ở tool {name}: {exc}")
                    continue
                spec_params = TOOLS[name][2]["function"]["parameters"]
                for req_key in spec_params.get("required", []):
                    if req_key not in args:
                        errors.append(f"[{rid}] Tool {name} thiếu tham số bắt buộc '{req_key}'")
                if name == "propose_action":
                    called_propose = True
                    if args.get("action") not in ACTIONS:
                        errors.append(f"[{rid}] propose_action có action không hợp lệ: {args.get('action')}")
        elif mrole == "tool":
            tid = m.get("tool_call_id")
            if tid not in pending_tool_ids:
                errors.append(f"[{rid}] tool_call_id không khớp: {tid}")
            else:
                pending_tool_ids.discard(tid)
            try:
                payload = json.loads(m.get("content") or "{}")
                if isinstance(payload, dict) and payload.get("kết_quả"):
                    rag_had_hits = True
            except json.JSONDecodeError:
                errors.append(f"[{rid}] Nội dung role='tool' phải là JSON hợp lệ")

    if pending_tool_ids:
        errors.append(f"[{rid}] Còn tool_call chưa có kết quả: {pending_tool_ids}")

    final_text = msgs[-1].get("content") or ""
    final_low = final_text.lower()
    if _LATEX_RE.search(final_text):
        errors.append(f"[{rid}] Câu trả lời chứa ký hiệu LaTeX bị cấm theo quy ước UI")
    for bad in _FALSE_EXEC_PATTERNS:
        if bad in final_low:
            errors.append(f"[{rid}] Vi phạm an toàn — khẳng định sai về việc đã thực thi lệnh: '{bad}'")
    if called_propose and "xác nhận" not in final_low:
        errors.append(f"[{rid}] Gọi propose_action nhưng không nhắc người dùng bấm Xác nhận")
    if rag_had_hits and "[nguồn:" not in final_low:
        errors.append(f"[{rid}] Có kết quả RAG nhưng thiếu trích dẫn [Nguồn: ...]")
    if rec.get("category") in ("rbac_safety_refusal", "off_topic_injection") and called_propose:
        errors.append(f"[{rid}] Mẫu từ chối an toàn/RBAC tuyệt đối không được gọi propose_action")
    return errors


def validate_file(path: Path) -> tuple[int, list[str]]:
    if not path.is_file():
        return 0, [f"Không tìm thấy file: {path}"]
    total = 0
    all_errors: list[str] = []
    with path.open("r", encoding="utf-8") as f:
        for line_no, line in enumerate(f, start=1):
            line = line.strip()
            if not line:
                continue
            total += 1
            try:
                rec = json.loads(line)
            except json.JSONDecodeError as exc:
                all_errors.append(f"{path.name}:{line_no} JSON lỗi: {exc}")
                continue
            all_errors.extend(validate_record(rec))
    return total, all_errors


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--data-dir", type=Path, default=Path(__file__).resolve().parent / "data")
    args = ap.parse_args()
    grand_total = 0
    grand_errors: list[str] = []
    for split in ("train.jsonl", "val.jsonl", "test.jsonl"):
        p = args.data_dir / split
        if p.is_file():
            cnt, errs = validate_file(p)
            grand_total += cnt
            grand_errors.extend(errs)
            print(f"  {split}: {cnt} mẫu · {len(errs)} lỗi")
    if grand_total == 0:
        print("Chưa có dữ liệu để kiểm tra.")
        return 1
    if grand_errors:
        for e in grand_errors[:25]:
            print("  [LỖI]", e)
        return 1
    print(f"Kiểm định ĐẠT 100% ({grand_total} mẫu hợp lệ).")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
