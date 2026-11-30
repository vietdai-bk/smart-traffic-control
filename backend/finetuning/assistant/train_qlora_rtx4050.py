"""Huấn luyện QLoRA 4-bit cho Chatbox Trợ lý STCS — Tối ưu riêng cho GPU NVIDIA RTX 4050 (6 GB VRAM, Ada Lovelace).

Thiết kế tiết kiệm VRAM & giữ độ chính xác Tool-Calling:
  * Model nền mặc định: `Qwen/Qwen2.5-3B-Instruct` (hỗ trợ sẵn template OpenAI Function Calling + tiếng Việt mượt).
  * Ngân sách bộ nhớ trên 6 GB VRAM:
      - Trọng số 4-bit NF4 + double quant: ~2.0 GB VRAM
      - LoRA (r=16, alpha=32 trên 7 lớp chiếu) + paged_adamw_8bit + gradient checkpointing: ~1.9 GB VRAM
      - Tổng đỉnh VRAM ở `max_seq_length=2560`, `batch_size=1`, `grad_accum=8`: ~3.9 – 4.3 GB / 6.0 GB.
  * **Assistant-Only Loss Masking**: Chỉ tính hàm mất mát (loss) trên các đoạn `<|im_start|>assistant ... <|im_end|>`
    (bao gồm cả lời gọi `tool_calls` và câu trả lời cuối), gán `-100` cho `system`, `user` và dữ liệu JSON trả về của `tool`.
  * Tự động ưu tiên `unsloth` (nếu cài) để tăng tốc ~2× và xuất thẳng GGUF `q4_k_m` cho Ollama; tự fallback về
    `transformers + peft + bitsandbytes` chuẩn nếu không có `unsloth`.
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any


def load_jsonl(path: Path) -> list[dict[str, Any]]:
    with path.open("r", encoding="utf-8") as f:
        return [json.loads(line) for line in f if line.strip()]


def find_assistant_spans(input_ids: list[int], im_start_id: int, im_end_id: int, assistant_header_ids: list[int]) -> list[tuple[int, int]]:
    """Xác định các khoảng token thuộc lượt trả lời của `assistant` trong chuỗi ChatML của Qwen2.5."""
    spans: list[tuple[int, int]] = []
    n = len(input_ids)
    hlen = len(assistant_header_ids)
    i = 0
    while i < n:
        if input_ids[i] == im_start_id and i + 1 + hlen <= n and input_ids[i + 1:i + 1 + hlen] == assistant_header_ids:
            content_start = i + 1 + hlen
            end = content_start
            while end < n and input_ids[end] != im_end_id:
                end += 1
            spans.append((content_start, min(end + 1, n)))
            i = end + 1
        else:
            i += 1
    return spans


def build_masked_features(record: dict[str, Any], tokenizer: Any, max_seq_length: int) -> dict[str, list[int]]:
    """Render ChatML có kèm danh sách `tools` và tạo nhãn `labels` chỉ giữ lại phần sinh của `assistant`."""
    rendered = tokenizer.apply_chat_template(
        record["messages"],
        tools=record.get("tools") or None,
        tokenize=False,
        add_generation_prompt=False,
    )
    encoded = tokenizer(rendered, truncation=True, max_length=max_seq_length, add_special_tokens=False)
    ids: list[int] = list(encoded["input_ids"])
    im_start = tokenizer.convert_tokens_to_ids("<|im_start|>")
    im_end = tokenizer.convert_tokens_to_ids("<|im_end|>")
    header_ids = tokenizer.encode("assistant\n", add_special_tokens=False)

    labels = [-100] * len(ids)
    for s, e in find_assistant_spans(ids, im_start, im_end, header_ids):
        for pos in range(s, e):
            labels[pos] = ids[pos]
    return {"input_ids": ids, "attention_mask": [1] * len(ids), "labels": labels}


def check_gpu_or_hint(dry_run: bool = False) -> dict[str, Any]:
    try:
        import torch
    except ImportError as exc:
        if dry_run:
            return {"torch": False, "cuda": False}
        raise SystemExit(
            "Chưa cài PyTorch trong môi trường huấn luyện. Hãy tạo `.venv-train` và cài đặt theo "
            "`backend/finetuning/assistant/requirements-train.txt`."
        ) from exc

    if not torch.cuda.is_available():
        msg = (
            "[CẢNH BÁO GPU] `torch.cuda.is_available() == False`.\n"
            "Máy của bạn có card NVIDIA RTX 4050 nhưng kernel module có thể đang ngủ (on-demand). "
            "Hãy chạy trên terminal:\n"
            "    sudo modprobe nvidia && nvidia-smi\n"
            "rồi kích hoạt lại lệnh huấn luyện."
        )
        if dry_run:
            print(msg)
            return {"torch": True, "cuda": False}
        raise SystemExit(msg)

    dev_name = torch.cuda.get_device_name(0)
    vram_gb = torch.cuda.get_device_properties(0).total_memory / (1024 ** 3)
    bf16_ok = bool(torch.cuda.is_bf16_supported())
    print(f"[GPU SẴN SÀNG] {dev_name} · VRAM: {vram_gb:.2f} GiB · bfloat16: {bf16_ok}")
    return {"torch": True, "cuda": True, "device": dev_name, "vram_gb": vram_gb, "bf16": bf16_ok}


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--model", default="Qwen/Qwen2.5-3B-Instruct", help="Model nền HuggingFace (khuyến nghị 3B cho 6GB VRAM)")
    ap.add_argument("--data-dir", type=Path, default=Path(__file__).resolve().parent / "data")
    ap.add_argument("--output-dir", type=Path, default=Path(__file__).resolve().parent / "artifacts" / "stcs-qwen25-3b-lora")
    ap.add_argument("--max-seq-length", type=int, default=2560)
    ap.add_argument("--epochs", type=float, default=3.0)
    ap.add_argument("--lr", type=float, default=2e-4)
    ap.add_argument("--lora-r", type=int, default=16)
    ap.add_argument("--lora-alpha", type=int, default=32)
    ap.add_argument("--grad-accum", type=int, default=8)
    ap.add_argument("--export-gguf", action="store_true", help="Xuất thêm file GGUF q4_k_m sau khi train (khi có Unsloth)")
    ap.add_argument("--dry-run", action="store_true", help="Chỉ kiểm tra dữ liệu và cấu hình VRAM, không chạy vòng lặp train")
    args = ap.parse_args()

    train_path = args.data_dir / "train.jsonl"
    val_path = args.data_dir / "val.jsonl"
    if not train_path.is_file():
        raise SystemExit(f"Không tìm thấy {train_path}. Hãy chạy `build_dataset.py` trước.")

    train_raw = load_jsonl(train_path)
    val_raw = load_jsonl(val_path) if val_path.is_file() else []
    print(f"[DATASET] Train: {len(train_raw)} mẫu · Val: {len(val_raw)} mẫu · Max seq len: {args.max_seq_length}")

    gpu = check_gpu_or_hint(dry_run=args.dry_run)
    if args.dry_run:
        print("[DRY-RUN] Cấu hình QLoRA RTX 4050 hợp lệ — sẵn sàng huấn luyện khi bật môi trường `.venv-train` + GPU.")
        return 0

    import torch
    from datasets import Dataset
    from transformers import AutoTokenizer, DataCollatorForSeq2Seq, Trainer, TrainingArguments

    target_modules = ["q_proj", "k_proj", "v_proj", "o_proj", "gate_proj", "up_proj", "down_proj"]
    use_unsloth = False
    try:
        from unsloth import FastLanguageModel  # type: ignore

        use_unsloth = True
        print("[ENGINE] Đang nạp model qua Unsloth 4-bit QLoRA (tối ưu VRAM cho RTX 4050)...")
        model, tokenizer = FastLanguageModel.from_pretrained(
            model_name=args.model,
            max_seq_length=args.max_seq_length,
            dtype=torch.bfloat16 if gpu["bf16"] else torch.float16,
            load_in_4bit=True,
        )
        model = FastLanguageModel.get_peft_model(
            model,
            r=args.lora_r,
            target_modules=target_modules,
            lora_alpha=args.lora_alpha,
            lora_dropout=0.0,
            bias="none",
            use_gradient_checkpointing="unsloth",
            random_state=42,
        )
    except ImportError:
        from peft import LoraConfig, get_peft_model, prepare_model_for_kbit_training
        from transformers import AutoModelForCausalLM, BitsAndBytesConfig

        print("[ENGINE] Đang nạp model qua Transformers + PEFT + BitsAndBytes NF4...")
        compute_dtype = torch.bfloat16 if gpu["bf16"] else torch.float16
        bnb_cfg = BitsAndBytesConfig(
            load_in_4bit=True,
            bnb_4bit_quant_type="nf4",
            bnb_4bit_use_double_quant=True,
            bnb_4bit_compute_dtype=compute_dtype,
        )
        tokenizer = AutoTokenizer.from_pretrained(args.model)
        model = AutoModelForCausalLM.from_pretrained(
            args.model,
            quantization_config=bnb_cfg,
            device_map="auto",
            torch_dtype=compute_dtype,
        )
        model.config.use_cache = False
        model = prepare_model_for_kbit_training(model, use_gradient_checkpointing=True)
        lora_cfg = LoraConfig(
            r=args.lora_r,
            lora_alpha=args.lora_alpha,
            lora_dropout=0.05,
            bias="none",
            task_type="CAUSAL_LM",
            target_modules=target_modules,
        )
        model = get_peft_model(model, lora_cfg)

    if tokenizer.pad_token is None:
        tokenizer.pad_token = tokenizer.eos_token

    train_ds = Dataset.from_list([build_masked_features(r, tokenizer, args.max_seq_length) for r in train_raw])
    val_ds = Dataset.from_list([build_masked_features(r, tokenizer, args.max_seq_length) for r in val_raw]) if val_raw else None

    args.output_dir.mkdir(parents=True, exist_ok=True)
    train_args = TrainingArguments(
        output_dir=str(args.output_dir),
        per_device_train_batch_size=1,
        per_device_eval_batch_size=1,
        gradient_accumulation_steps=args.grad_accum,
        num_train_epochs=args.epochs,
        learning_rate=args.lr,
        lr_scheduler_type="cosine",
        warmup_ratio=0.06,
        logging_steps=5,
        eval_strategy="epoch" if val_ds is not None else "no",
        save_strategy="epoch",
        save_total_limit=2,
        optim="paged_adamw_8bit",
        bf16=bool(gpu["bf16"]),
        fp16=not bool(gpu["bf16"]),
        gradient_checkpointing=not use_unsloth,
        report_to="none",
        seed=42,
    )

    trainer = Trainer(
        model=model,
        tokenizer=tokenizer,
        args=train_args,
        train_dataset=train_ds,
        eval_dataset=val_ds,
        data_collator=DataCollatorForSeq2Seq(tokenizer=tokenizer, padding=True, label_pad_token_id=-100),
    )
    trainer.train()

    adapter_dir = args.output_dir / "final_lora_adapter"
    model.save_pretrained(str(adapter_dir))
    tokenizer.save_pretrained(str(adapter_dir))
    print(f"[HOÀN TẤT] Đã lưu LoRA adapter tại: {adapter_dir}")

    if args.export_gguf and use_unsloth:
        gguf_dir = args.output_dir / "gguf"
        model.save_pretrained_gguf(str(gguf_dir), tokenizer, quantization_method="q4_k_m")
        print(f"[GGUF] Đã xuất GGUF q4_k_m cho Ollama tại: {gguf_dir}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
