#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
training/diag_batch.py —— 定位 loss=nan 的 batch 边界

现象：batch=1 正常（loss 0.63），batch=16 从第一步就 nan。
本脚本一次性测 batch 1/2/4/8/16，找出从哪一档开始坏，并顺带对比
「带 padding」和「同长度无 padding」两种构造，判断到底是 padding 还是 batch 维度。

用法：
    HF_HUB_OFFLINE=1 python training/diag_batch.py \
        --model /root/autodl-tmp/models/Qwen3.5-4B \
        --data /root/autodl-tmp/sft.clean.jsonl
"""
from __future__ import annotations

import argparse
import json
import os
import sys

import torch
from peft import LoraConfig, get_peft_model, prepare_model_for_kbit_training

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import sft as S  # noqa: E402


def make_batch(recs, tok, max_len, same_len=False):
    """把若干条记录编成一批；same_len=True 时全部截断到最短公共长度（无 padding）"""
    encs = []
    for r in recs:
        text = tok.apply_chat_template(r["messages"], tokenize=False, add_generation_prompt=False)
        ids, labels = S.build_labels(text, r["messages"], tok)
        encs.append((ids[:max_len], labels[:max_len]))

    if same_len:
        L = min(len(i) for i, _ in encs)
        encs = [(i[:L], l[:L]) for i, l in encs]

    maxlen = max(len(i) for i, _ in encs)
    input_ids, labels, attn = [], [], []
    for ids, lab in encs:
        pad = maxlen - len(ids)
        input_ids.append(ids + [tok.pad_token_id] * pad)
        labels.append(lab + [-100] * pad)
        attn.append([1] * len(ids) + [0] * pad)
    return {
        "input_ids": torch.tensor(input_ids, device=0),
        "labels": torch.tensor(labels, device=0),
        "attention_mask": torch.tensor(attn, device=0),
    }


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
    recs = [r for r in recs if len(r["meta"]["tools"]) >= 2][:16]
    print(f"取 {len(recs)} 条样本做诊断\n")

    print("加载模型（4bit）...")
    model = S.load_base(args.model, quant=True)
    model.config.use_cache = False
    model = prepare_model_for_kbit_training(model, use_gradient_checkpointing=False)
    for name, p in model.named_parameters():
        if name.startswith("model.visual") or name.startswith("mtp"):
            p.requires_grad = False
    model = get_peft_model(model, LoraConfig(
        r=args.lora_r, lora_alpha=64, lora_dropout=0.0,
        bias="none", task_type="CAUSAL_LM",
        target_modules=["q_proj", "k_proj", "v_proj", "o_proj",
                        "gate_proj", "up_proj", "down_proj"]))
    model.train()

    def probe(bs, same_len, tag):
        batch = make_batch(recs[:bs], tok, args.max_length, same_len=same_len)
        n_sup = int((batch["labels"] != -100).sum())
        for k in batch:
            batch[k] = batch[k].to(0)
        try:
            out = model(**batch)
            loss = out.loss
            v = loss.item()
            flag = "  <-- NaN!" if (v != v) else ""
            print(f"  {tag:<26} bs={bs:<3} 序列 {batch['input_ids'].shape[1]:<5} "
                  f"有效label {n_sup:<5} loss = {v:.4f}{flag}")
            # 再跑一次 backward，看梯度是否也坏
            loss.backward()
            gnorm = torch.nn.utils.clip_grad_norm_(
                [p for p in model.parameters() if p.requires_grad], 1.0)
            print(f"  {'':<26} {'':<6} {'':<11} {'':<10} grad_norm = {gnorm.item():.4f}"
                  + ("  <-- NaN!" if gnorm.item() != gnorm.item() else ""))
            model.zero_grad(set_to_none=True)
        except Exception as e:  # noqa: BLE001
            print(f"  {tag:<26} bs={bs:<3} 抛异常: {type(e).__name__}: {str(e)[:90]}")

    print("\n=== A. 带 padding（真实 collate 行为）===")
    for bs in (1, 2, 4, 8, 16):
        probe(bs, False, "带padding")

    print("\n=== B. 同长度无 padding（截断到最短）===")
    for bs in (1, 2, 4, 8, 16):
        probe(bs, True, "无padding")

    if torch.cuda.is_available():
        print(f"\n显存峰值 {torch.cuda.max_memory_allocated()/1024**3:.2f} GB")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
