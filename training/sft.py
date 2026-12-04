#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
training/sft.py —— Qwen3.5-4B QLoRA SFT

为什么不用 TRL 的 SFTTrainer
----------------------------
Qwen3.5-4B 是 **多模态** 模型（architectures = Qwen3_5ForConditionalGeneration，
带 visual tower 和 mtp 多token预测头）。TRL 的 SFTTrainer 对 VL 模型的
processor/collator 处理随版本漂移很厉害，而我们要做的只是「纯文本、只对 assistant
算 loss」这一件简单的事。所以这里直接用 transformers 的 Trainer + peft，
行为完全可控。

权重结构（实测）
----------------
    model.language_model.*   426 个张量   <- LoRA 挂这里
    model.visual.*           297 个张量   <- 冻结
    mtp.*                     14 个张量   <- 冻结（推理用不到）

用法
----
    python training/sft.py --data training/data/sft.jsonl --dry-run   # 只验证标签掩码
    python training/sft.py --data training/data/sft.jsonl --epochs 3  # 正式训练

产出
----
    training/outputs/sft-lora/      adapter + tokenizer
    training/outputs/sft-lora/train_meta.json
"""
from __future__ import annotations

import argparse
import inspect
import json
import math
import os
import sys

import torch
from datasets import Dataset
from peft import LoraConfig, get_peft_model, prepare_model_for_kbit_training
from transformers import (
    AutoTokenizer,
    BitsAndBytesConfig,
    Trainer,
    TrainerCallback,
    TrainingArguments,
)

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DEFAULT_MODEL = os.path.join(ROOT, "training", "models", "Qwen3.5-4B")
DEFAULT_OUT = os.path.join(ROOT, "training", "outputs", "sft-lora")

TARGET_MODULES = ["q_proj", "k_proj", "v_proj", "o_proj",
                  "gate_proj", "up_proj", "down_proj"]


def load_base(model_path: str, dtype=torch.bfloat16, quant: bool = True):
    """按 arch 选类；VL 模型优先用具体类，避免 AutoModel 乱映射

    quant=True  走 4bit（省显存，适合 8~24GB 卡）
    quant=False 走 bf16 全精度（显存够时更快，没有反量化开销）
    """
    import transformers as T

    # transformers 5.x 默认会去 HF Hub 拉「kernels」预编译内核（kernels-community/*），
    # 离线/无网时会直接抛异常而不是降级。我们不需要它，显式关掉。
    kw = dict(torch_dtype=dtype, device_map={"": 0}, use_kernels=False)
    if quant:
        kw["quantization_config"] = BitsAndBytesConfig(
            load_in_4bit=True,
            bnb_4bit_quant_type="nf4",
            bnb_4bit_compute_dtype=dtype,
            bnb_4bit_use_double_quant=True,
        )

    # 按 config 里的 architectures 选类，纯文本模型和 VL 模型都能吃。
    # 纯文本（Qwen3-4B: Qwen3ForCausalLM）优先用 AutoModelForCausalLM，
    # 它不依赖 causal_conv1d / chunk_gated_delta_rule 这些编译内核。
    from transformers import AutoConfig  # noqa: PLC0415
    archs = (AutoConfig.from_pretrained(model_path).architectures or [""])
    arch = archs[0]
    print(f"模型架构: {arch}")

    if arch.endswith("ForCausalLM"):
        print("使用 AutoModelForCausalLM（纯文本）")
        return T.AutoModelForCausalLM.from_pretrained(model_path, **kw)

    cls = getattr(T, arch, None)
    if cls is not None:
        print(f"使用 {arch}")
        return cls.from_pretrained(model_path, **kw)
    for name in ("AutoModelForImageTextToText", "AutoModelForVision2Seq"):
        cls = getattr(T, name, None)
        if cls is not None:
            print(f"使用 {name}")
            return cls.from_pretrained(model_path, **kw)
    raise RuntimeError(f"找不到能加载 {arch} 的模型类")


class LogToFile(TrainerCallback):
    """把每个 logging 点写进 <out>/train_log.jsonl，终端断了也能查"""

    def __init__(self, path: str):
        self.path = path

    def on_log(self, args, state, control, logs=None, **kwargs):  # noqa: ANN001
        if not logs:
            return
        with open(self.path, "a", encoding="utf-8") as f:
            f.write(json.dumps({"step": state.global_step, **logs}, ensure_ascii=False) + "\n")


def build_labels(text: str, messages: list, tok) -> tuple[list[int], list[int]]:
    """整段对话编码一次，然后只让 assistant 段的 token 参与 loss。

    做法：先在渲染后的文本里按顺序定位每条 assistant 内容的字符区间
    （用移动游标避免重复串误定位），再用 offset_mapping 把字符区间映射到 token。
    """
    enc = tok(text, add_special_tokens=False, return_offsets_mapping=True)
    ids = enc["input_ids"]
    offsets = enc["offset_mapping"]
    labels = [-100] * len(ids)

    cursor = 0
    spans = []
    for m in messages:
        if m["role"] != "assistant":
            continue
        content = m["content"]
        idx = text.find(content, cursor)
        if idx < 0:
            continue
        spans.append((idx, idx + len(content)))
        cursor = idx + len(content)
    if not spans:
        return ids, labels

    for i, (s, e) in enumerate(offsets):
        if s == e:          # 特殊 token
            continue
        for (ss, ee) in spans:
            if s >= ss and e <= ee:
                labels[i] = ids[i]
                break
    return ids, labels


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--model", default=DEFAULT_MODEL)
    ap.add_argument("--data", default=os.path.join(ROOT, "training", "data", "sft.jsonl"))
    ap.add_argument("--out", default=DEFAULT_OUT)
    ap.add_argument("--epochs", type=float, default=3)
    ap.add_argument("--lr", type=float, default=1e-4)
    ap.add_argument("--max-length", type=int, default=2048)
    ap.add_argument("--batch", type=int, default=1)
    ap.add_argument("--grad-accum", type=int, default=16)
    ap.add_argument("--lora-r", type=int, default=32)
    ap.add_argument("--lora-alpha", type=int, default=64)
    ap.add_argument("--lora-dropout", type=float, default=0.05)
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--group-by-length", action="store_true", help="按长度分组成批，消除 padding")
    ap.add_argument("--dtype", default="bf16", choices=["bf16", "fp32"],
                    help="非 4bit 时的计算精度。bf16 在 Blackwell 的线性注意力层会 nan，该用 fp32")
    ap.add_argument("--no-4bit", action="store_true", help="用 bf16 全精度加载（显存够时更快）")
    ap.add_argument("--max-steps", type=int, default=-1, help="冒烟用：只跑 N 步")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    if not os.path.isdir(args.model):
        print(f"找不到模型目录 {args.model}", file=sys.stderr)
        return 1

    tok = AutoTokenizer.from_pretrained(args.model)
    if tok.pad_token is None:
        tok.pad_token = tok.eos_token

    raw = [json.loads(l) for l in open(args.data, encoding="utf-8") if l.strip()]
    # 过滤坏样本：只有 finish 而没有实际工具动作的轨迹。
    # 但下面两类是合法的一条动作轨迹，不能一起砍掉：
    #   content  没有工具，本身就是「直接产出卡片」
    #   clarify  正解就是单个 ask_user（反问）
    def _keep(r):
        m = r["meta"]
        if m.get("kind") == "content":
            return True
        tools = m.get("tools") or []
        if tools == ["ask_user"]:
            return True
        return len(tools) >= 2

    before = len(raw)
    raw = [r for r in raw if _keep(r)]
    n_content = sum(1 for r in raw if r["meta"].get("kind") == "content")
    print(f"读取 {before} 条，过滤掉 {before - len(raw)} 条坏样本，剩 {len(raw)} 条"
          f"（其中 content {n_content} 条）")
    if args.limit:
        raw = raw[: args.limit]

    run_dtype = torch.float32 if args.dtype == "fp32" else torch.bfloat16
    if args.dtype == "fp32":
        # fp32 的 matmul 默认很慢；开 TF32 后接近 bf16 的吞吐，精度仍显著高于 bf16
        torch.backends.cuda.matmul.allow_tf32 = True
        torch.backends.cudnn.allow_tf32 = True
        print("精度：fp32 + TF32")

    os.makedirs(args.out, exist_ok=True)
    log_path = os.path.join(args.out, "train_log.jsonl")
    if os.path.exists(log_path):
        os.remove(log_path)

    print("加载模型（4bit）...")
    model = load_base(args.model, dtype=run_dtype, quant=not args.no_4bit)
    model.config.use_cache = False
    if not args.no_4bit:
        model = prepare_model_for_kbit_training(model, use_gradient_checkpointing=True)
    else:
        # 不走 kbit 训练时没人替我们开梯度检查点，显式开，否则显存会爆
        model.gradient_checkpointing_enable(
            gradient_checkpointing_kwargs={"use_reentrant": False})
    print("加载方式：", "4bit (nf4)" if not args.no_4bit else f"{args.dtype} 全精度")

    # 视觉塔与 MTP 头显式冻结（PEFT 本身也只训 LoRA，这里再确认一遍）
    frozen = 0
    for name, p in model.named_parameters():
        if name.startswith("model.visual") or name.startswith("mtp"):
            p.requires_grad = False
            frozen += 1
    print(f"显式冻结 {frozen} 个视觉/MTP 参数张量")

    lora = LoraConfig(
        r=args.lora_r, lora_alpha=args.lora_alpha, lora_dropout=args.lora_dropout,
        bias="none", task_type="CAUSAL_LM", target_modules=TARGET_MODULES,
    )
    model = get_peft_model(model, lora)
    model.print_trainable_parameters()

    # ---- 预处理：渲染 + 掩码 ----
    def to_example(rec):
        text = tok.apply_chat_template(rec["messages"], tokenize=False,
                                       add_generation_prompt=False)
        ids, labels = build_labels(text, rec["messages"], tok)
        if len(ids) > args.max_length:
            ids = ids[: args.max_length]
            labels = labels[: args.max_length]
        return {"input_ids": ids, "labels": labels, "n_tok": len(ids)}

    ds = Dataset.from_list(raw).map(to_example, remove_columns=["messages", "meta"])
    before_f = len(ds)
    # 截断后可能整段都是 -100（例如 seq 太小，assistant 段被切掉）。
    # 这种样本对 loss 毫无贡献，留着只会让 loss 恒等于 0，必须剔除。
    ds = ds.filter(lambda x: any(l != -100 for l in x["labels"]))
    print(f"样本 {len(ds)} 条（截断后无监督 token 剔除 {before_f - len(ds)} 条）")
    if len(ds) == 0:
        print("!! 没有任何可用样本：max_length 太小，系统提示本身就吃掉了全部长度", file=sys.stderr)
        return 3

    if args.dry_run:
        ex = ds[0]
        n_sup = sum(1 for l in ex["labels"] if l != -100)
        print("\n=== dry-run ===")
        print("首条 token 数:", len(ex["input_ids"]), "参与 loss 的 token:", n_sup)
        print("解码受训片段：")
        print(repr(tok.decode([t for t, l in zip(ex["input_ids"], ex["labels"]) if l != -100])[:300]))
        return 0

    def collate(batch):
        maxlen = max(len(b["input_ids"]) for b in batch)
        input_ids, labels, attn = [], [], []
        for b in batch:
            pad = maxlen - len(b["input_ids"])
            input_ids.append(b["input_ids"] + [tok.pad_token_id] * pad)
            labels.append(b["labels"] + [-100] * pad)
            attn.append([1] * len(b["input_ids"]) + [0] * pad)
        return {
            "input_ids": torch.tensor(input_ids),
            "labels": torch.tensor(labels),
            "attention_mask": torch.tensor(attn),
        }

    # transformers 5.x 删掉了 warmup_ratio（只剩 warmup_steps），这里按签名自适应，
    # 免得每次升版都被打断。
    steps_planned = math.ceil(len(ds) * args.epochs / max(1, args.batch * args.grad_accum))
    if args.max_steps and args.max_steps > 0:
        steps_planned = args.max_steps
    ta_kw = {
        "output_dir": args.out,
        "num_train_epochs": args.epochs,
        "per_device_train_batch_size": args.batch,
        "gradient_accumulation_steps": args.grad_accum,
        "learning_rate": args.lr,
        "lr_scheduler_type": "cosine",
        "warmup_ratio": 0.03,
        "warmup_steps": max(1, int(steps_planned * 0.03)),
        "logging_steps": 10,
        "save_strategy": "epoch",
        "save_total_limit": 2,
        "bf16": args.dtype == "bf16" and not args.no_4bit,
        "fp16": False,
        "gradient_checkpointing": True,
        "gradient_checkpointing_kwargs": {"use_reentrant": False},
        "report_to": [],
        "remove_unused_columns": False,
        # Windows 的 spawn 方式无法 pickle 局部 collate 函数，必须 0 worker
        "dataloader_num_workers": 0 if os.name == "nt" else 2,
        "max_steps": args.max_steps,
        # transformers 5.x 移除了 group_by_length，改用 train_sampling_strategy
        "train_sampling_strategy": "group_by_length" if args.group_by_length else "random",
        "length_column_name": "n_tok",
    }
    ta_params = set(inspect.signature(TrainingArguments.__init__).parameters)
    dropped = [k for k in ta_kw if k not in ta_params]
    if dropped:
        print(f"（当前 transformers 不支持这些参数，已忽略：{dropped}）")
    targs = TrainingArguments(**{k: v for k, v in ta_kw.items() if k in ta_params})

    trainer = Trainer(model=model, args=targs, train_dataset=ds, data_collator=collate,
                      callbacks=[LogToFile(log_path)])
    trainer.train()

    nan_steps = [x for x in trainer.state.log_history
                 if isinstance(x.get("loss"), float) and x["loss"] != x["loss"]]
    if nan_steps:
        print(f"!! 检测到 {len(nan_steps)} 个 nan loss，训练没学进去，别开全量", file=sys.stderr)

    if torch.cuda.is_available():
        peak = torch.cuda.max_memory_allocated() / 1024**3
        reserved = torch.cuda.max_memory_reserved() / 1024**3
        print(f"\n显存峰值 allocated {peak:.2f} GB / reserved {reserved:.2f} GB")

    os.makedirs(args.out, exist_ok=True)
    model.save_pretrained(args.out)
    tok.save_pretrained(args.out)
    json.dump({
        "base_model": args.model, "data": args.data, "n": len(ds),
        "epochs": args.epochs, "lr": args.lr, "max_length": args.max_length,
        "lora": {"r": args.lora_r, "alpha": args.lora_alpha, "dropout": args.lora_dropout,
                 "targets": TARGET_MODULES},
        "batch": args.batch, "grad_accum": args.grad_accum,
    }, open(os.path.join(args.out, "train_meta.json"), "w", encoding="utf-8"),
        ensure_ascii=False, indent=2)
    print(f"完成，adapter 在 {args.out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
