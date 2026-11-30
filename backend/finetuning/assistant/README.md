# Huấn luyện QLoRA & Đánh giá Chatbox Trợ lý STCS (Tối ưu RTX 4050 — 6 GB VRAM)

Thư mục này cung cấp quy trình khép kín để huấn luyện có giám sát (**SFT / 4-bit QLoRA**) cho **Chatbox Trợ lý vận hành** (đa lượt + gọi 8 tools thực tế + trích dẫn RAG + tuân thủ RBAC & Safety Interlock), tách biệt với bộ xuất dữ liệu JSON 1 lượt của *LLM Supervisor tầng 3* ở thư mục cha.

---

## 1. Kiến trúc & Ngân sách VRAM trên RTX 4050 (6 GB)

- **Model nền mặc định:** `Qwen/Qwen2.5-3B-Instruct` (hỗ trợ sẵn template OpenAI Function Calling + tiếng Việt tốt).
- **Kỹ thuật huấn luyện:** 4-bit NF4 + `bfloat16` (kiến trúc Ada Lovelace) + LoRA (`r=16, alpha=32`) + `paged_adamw_8bit` + **Assistant-Only Loss Masking** (chỉ tính loss trên token trả lời và `tool_calls` của `assistant`, gán `-100` cho `system`/`user`/`tool`).
- **Mức chiếm dụng VRAM khi train (`max_seq_length=2560`):** `~3.9 – 4.3 GB / 6.0 GB VRAM`.
- **Mức chiếm dụng VRAM khi phục vụ qua Ollama (`Q4_K_M`):** `~2.3 GB VRAM` (~70–95 tokens/s, còn dư > 3 GB VRAM để chạy đồng thời YOLO nhận diện camera).

---

## 2. Quy trình thực hiện từng bước

### Bước 1 — Đánh thức GPU RTX 4050 & Tạo môi trường train riêng
Trên Ubuntu ở chế độ `prime-select on-demand`, kiểm tra nạp kernel module NVIDIA trước khi train:

```bash
sudo modprobe nvidia && nvidia-smi
python3 -m venv backend/.venv-train
backend/.venv-train/bin/pip install --upgrade pip
backend/.venv-train/bin/pip install -r backend/finetuning/assistant/requirements-train.txt
```

### Bước 2 — Tạo & Kiểm định bộ dữ liệu Multi-turn Tool Calling (Gồm cả RAG)
Kết hợp các lượt chat thực tế được người vận hành bấm **👍** trong `stcs.db` (`assistant_turns`) và bộ mẫu chuẩn 6 nhóm kịch bản:

```bash
# 1. Sinh train.jsonl / val.jsonl / test.jsonl (tách theo nhóm tình huống chống rò rỉ)
backend/.venv/bin/python backend/finetuning/assistant/build_dataset.py

# 2. Kiểm định nghiêm ngặt schema 8 tools, phân quyền RBAC, trích dẫn [Nguồn: ...] và quy tắc an toàn
backend/.venv/bin/python backend/finetuning/assistant/validate_dataset.py
```

### Bước 3 — Chạy huấn luyện QLoRA trên RTX 4050

```bash
# Kiểm tra khô cấu hình trước khi train:
backend/.venv/bin/python backend/finetuning/assistant/train_qlora_rtx4050.py --dry-run

# Chạy huấn luyện thực tế trên môi trường .venv-train (thêm --export-gguf nếu đã cài unsloth):
backend/.venv-train/bin/python backend/finetuning/assistant/train_qlora_rtx4050.py --epochs 3
```

Adapter LoRA sau khi huấn luyện được lưu tại `backend/finetuning/assistant/artifacts/stcs-qwen25-3b-lora/final_lora_adapter`.

### Bước 4 — Triển khai vào Ollama & Đánh giá định lượng (`eval_assistant.py`)

```bash
cd backend/finetuning/assistant
ollama create stcs-assistant -f Modelfile.ollama
cd ../../..

# Chạy bộ benchmark đánh giá độ chính xác chọn tool, schema, trích dẫn RAG và tuân thủ RBAC:
backend/.venv/bin/python backend/finetuning/assistant/eval_assistant.py \
  --base-url http://127.0.0.1:11434/v1 \
  --model stcs-assistant
```

### Bước 5 — Kết nối vào hệ thống STCS đang chạy
Mở file `backend/.env` và trỏ riêng Chatbox sang model vừa triển khai (giữ nguyên Groq cho Supervisor tầng 3 hoặc dùng chung đều được):

```env
STCS_ASSISTANT_BASE_URL=http://127.0.0.1:11434/v1
STCS_ASSISTANT_MODEL=stcs-assistant
STCS_RAG_ENABLED=1
```

Khởi động lại `./start.sh`, mở **Trợ lý AI & Báo cáo** — huy hiệu góc phải sẽ hiển thị `Ollama · stcs-assistant`.
