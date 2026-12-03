#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
training/diag_step.py —— 分离「TF32 / 梯度检查点 / 反向传播」谁是 nan 元凶

已知：
  fp32 前向（无 TF32、无反向）   -> 干净
  fp32 训练（有 TF32、有 GC、有反向）-> 第 1 步就 nan

本脚本在同一个进程里依次试三种组合，只跑 bs=1 的真实样本：
    A. fp32, TF32 关, GC 关
    B. fp32, TF32 开, GC 关
    C. fp32, TF32 关, GC 开
打印每种的 loss 与 grad_norm，一次定位。

用法：
    HF_HUB_OFFLINE=1 python training/diag_step.py \
        --model /root/autodl-tmp/models/Qwen3.5-4B \
        --data /root/autodl-tmp/sft.clean.jsonl
"""
from __future__ import annotations

import argparse
import json
import os
import sys

import torch
from peft import LoraConfig, get_peft_model

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import sft as S  # noqa: E402


def one_step(model, batch, tag):
    """跑一次前向+反向，返回 (loss, grad_norm)"""
    model.zero_grad(set_to_none=True)
    try:
        out = model(**batch)
        loss = out.loss
        lv = loss.item()
        loss.backward()
        gnorm = torch.nn.utils.clip_grad_norm_(
            [p for p in model.parameters() if p.requires_grad], 1.0).item()
    except Exception as e:  # noqa: BLE001
        print(f"  {tag:<34} 抛异常 {type(e).__name__}: {str(e)[:80]}")
        return None, None
    bad_l = " NaN!" if lv != lv else ""
    bad_g = " NaN!" if gnorm != gnorm else ""
    print(f"  {tag:<34} loss {lv:9.4f}{bad_l:<6} grad_norm {gnorm:9.4f}{bad_g}")
    return lv, gnorm


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--model", required=True)
    ap.add_argument("--data", required=True)
    ap.add_argument("--max-length", type=int, default=1536)
    ap.add_argument("--lora-r", type=int, default=32)
    args = ap.parse_args()

    tok = S.AutoTokenizer.from_pretrained(args.model)
    if tok.pad_token is None:
        tok.pad_token = tok.eos_token

    recs = [json.loads(l) for l in open(args.data, encoding="utf-8") if l.strip()]
    rec = next(r for r in recs if len(r["meta"]["tools"]) >= 2)
    text = tok.apply_chat_template(rec["messages"], tokenize=False, add_generation_prompt=False)
    ids, labels = S.build_labels(text, rec["messages"], tok)
    ids, labels = ids[: args.max_length], labels[: args.max_length]
    batch = {
        "input_ids": torch.tensor([ids], device=0),
        "labels": torch.tensor([labels], device=0),
        "attention_mask": torch.ones(1, len(ids), dtype=torch.long, device=0),
    }
    print(f"样本 token {len(ids)}，有效 label {sum(1 for x in labels if x != -100)}\n")

    print("加载模型（fp32，不用 4bit）...")
    model = S.load_base(args.model, dtype=torch.float32, quant=False)
    model = get_peft_model(model, LoraConfig(
        r=args.lora_r, lora_alpha=64, lora_dropout=0.0,
        bias="none", task_type="CAUSAL_LM",
        target_modules=["q_proj", "k_proj", "v_proj", "o_proj",
                        "gate_proj", "up_proj", "down_proj"]))
    model.train()

    print("\n=== 三种组合 ===")

    # A: TF32 关 + GC 关
    torch.backends.cuda.matmul.allow_tf32 = False
    torch.backends.cudnn.allow_tf32 = False
    model.gradient_checkpointing_disable()
    one_step(model, batch, "A  fp32, TF32关, GC关")

    # B: TF32 开 + GC 关
    torch.backends.cuda.matmul.allow_tf32 = True
    torch.backends.cudnn.allow_tf32 = True
    model.gradient_checkpointing_disable()
    one_step(model, batch, "B  fp32, TF32开, GC关")

    # C: TF32 关 + GC 开
    torch.backends.cuda.matmul.allow_tf32 = False
    torch.backends.cudnn.allow_tf32 = False
    model.gradient_checkpointing_enable(
        gradient_checkpointing_kwargs={"use_reentrant": False})
    one_step(model, batch, "C  fp32, TF32关, GC开")

    print(f"\n显存峰值 {torch.cuda.max_memory_allocated()/1024**3:.2f} GB")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
