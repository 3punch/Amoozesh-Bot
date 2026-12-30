"""LoRA/QLoRA سبک برای مدل کوچک فارسی (پیش‌فرض: gemma3:2b).

Loop:
    python build_lora_dataset.py
    python train_lora.py                       # برای gemma-3-2b-it (نیاز به HF_TOKEN)
    python train_lora.py --base-model Qwen/Qwen2.5-1.5B-Instruct --max-steps 10  # تست سریع

نکتهٔ مهم: LoRA فقط «قالب پاسخ و وفاداری به اطلاعات» را تقویت می‌کند، جایگزین
RAG و distilled_professors.json نیست. حقایق هر ترم باید از همان فایل‌های داده بیایند.
"""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path

import torch
from peft import LoraConfig, TaskType, get_peft_model, prepare_model_for_kbit_training
from transformers import (
    AutoModelForCausalLM,
    AutoTokenizer,
    Trainer,
    TrainingArguments,
)

try:
    from transformers import BitsAndBytesConfig

    HAS_BNB = True
except ImportError:
    BitsAndBytesConfig = None
    HAS_BNB = False


def load_examples(path: Path, split: str) -> list[dict]:
    items = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        obj = json.loads(line)
        if obj.get("split") == split:
            items.append(obj)
    return items


class GroundedDataset(torch.utils.data.Dataset):
    """فقط توکن‌های پاسخ مدل در loss حساب می‌شوند."""

    def __init__(self, examples: list[dict], tokenizer, max_length: int):
        self.rows = []
        for ex in examples:
            msgs = ex["messages"]
            prompt = (
                "".join(f"<{m['role']}>\n{m['content']}\n</{m['role']}>\n" for m in msgs[:-1])
                + "<assistant>\n"
            )
            answer = msgs[-1]["content"] + tokenizer.eos_token
            p_ids = tokenizer.encode(prompt, add_special_tokens=False)
            a_ids = tokenizer.encode(answer, add_special_tokens=False)
            ids = (p_ids + a_ids)[:max_length]
            labels = ([-100] * len(p_ids) + a_ids)[:max_length]
            if len(ids) > 8 and any(x != -100 for x in labels):
                self.rows.append({"input_ids": ids, "labels": labels})

    def __len__(self):
        return len(self.rows)

    def __getitem__(self, idx):
        return self.rows[idx]


def collate(batch: list[dict], pad_id: int) -> dict:
    width = max(len(r["input_ids"]) for r in batch)
    input_ids, labels, attention = [], [], []
    for row in batch:
        pad = width - len(row["input_ids"])
        input_ids.append(row["input_ids"] + [pad_id] * pad)
        labels.append(row["labels"] + [-100] * pad)
        attention.append([1] * len(row["input_ids"]) + [0] * pad)
    return {
        "input_ids": torch.tensor(input_ids, dtype=torch.long),
        "labels": torch.tensor(labels, dtype=torch.long),
        "attention_mask": torch.tensor(attention, dtype=torch.long),
    }


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--base-model", default="google/gemma-3-2b-it")
    parser.add_argument("--data", default="lora_dataset.jsonl")
    parser.add_argument("--out", default="lora_adapter")
    parser.add_argument("--epochs", type=float, default=3.0)
    parser.add_argument("--lr", type=float, default=2e-4)
    parser.add_argument("--r", type=int, default=8)
    parser.add_argument("--alpha", type=int, default=16)
    parser.add_argument("--max-length", type=int, default=1536)
    parser.add_argument("--batch-size", type=int, default=1)
    parser.add_argument("--grad-accum", type=int, default=8)
    parser.add_argument("--max-steps", type=int, default=-1)
    parser.add_argument("--no-4bit", action="store_true")
    args = parser.parse_args()

    root = Path(__file__).resolve().parent
    data_path = Path(args.data)
    if not data_path.is_absolute():
        data_path = root / data_path
    out_path = Path(args.out)
    if not out_path.is_absolute():
        out_path = root / out_path

    train_items = load_examples(data_path, "train")
    val_items = load_examples(data_path, "val")
    if not train_items:
        raise SystemExit(f"هیچ نمونهٔ train در {data_path} یافت نشد.")
    print(f"دیتاست: {len(train_items)} train / {len(val_items)} val")

    tokenizer = AutoTokenizer.from_pretrained(args.base_model, token=os.getenv("HF_TOKEN"))
    if tokenizer.pad_token is None:
        tokenizer.pad_token = tokenizer.eos_token

    use_cuda = torch.cuda.is_available()
    use_4bit = use_cuda and not args.no_4bit and HAS_BNB
    quant = (
        BitsAndBytesConfig(
            load_in_4bit=True,
            bnb_4bit_quant_type="nf4",
            bnb_4bit_compute_dtype=torch.bfloat16,
            bnb_4bit_use_double_quant=True,
        )
        if use_4bit
        else None
    )
    model = AutoModelForCausalLM.from_pretrained(
        args.base_model,
        token=os.getenv("HF_TOKEN"),
        quantization_config=quant,
        device_map="auto" if use_cuda else None,
        torch_dtype=torch.bfloat16 if use_cuda else torch.float32,
    )
    model.config.use_cache = False
    if use_4bit:
        model = prepare_model_for_kbit_training(model)

    lora = LoraConfig(
        task_type=TaskType.CAUSAL_LM,
        r=args.r,
        lora_alpha=args.alpha,
        lora_dropout=0.05,
        bias="none",
        target_modules=["q_proj", "k_proj", "v_proj", "o_proj"],
    )
    model = get_peft_model(model, lora)
    model.print_trainable_parameters()

    train_ds = GroundedDataset(train_items, tokenizer, args.max_length)
    val_ds = GroundedDataset(val_items, tokenizer, args.max_length)

    training_args = TrainingArguments(
        output_dir=str(out_path / "_trainer"),
        num_train_epochs=args.epochs,
        max_steps=args.max_steps,
        per_device_train_batch_size=args.batch_size,
        per_device_eval_batch_size=args.batch_size,
        gradient_accumulation_steps=args.grad_accum,
        learning_rate=args.lr,
        logging_steps=10,
        eval_strategy="epoch" if val_ds and args.max_steps < 0 else "no",
        save_strategy="no",
        bf16=use_cuda,
        gradient_checkpointing=True,
        report_to="none",
        remove_unused_columns=False,
    )
    trainer = Trainer(
        model=model,
        args=training_args,
        train_dataset=train_ds,
        eval_dataset=val_ds if val_ds else None,
        data_collator=lambda batch: collate(batch, tokenizer.pad_token_id),
    )
    trainer.train()
    model.save_pretrained(str(out_path))
    tokenizer.save_pretrained(str(out_path))
    print(f"✅ LoRA ذخیره شد: {out_path} — برای ارزیابی eval/golden.json را اجرا کن.")


if __name__ == "__main__":
    main()
