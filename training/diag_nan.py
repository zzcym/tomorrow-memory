#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
training/diag_nan.py —— 模型体检：绕开 bnb 与训练框架，直接看 logits

背景：训练第一次跑（bs1）loss 正常，装过 flash-linear-attention 之后连 bs=1 都 nan。
需要区分：是模型文件/依赖坏了，还是我们自己的 loss/label 路径有问题。

本脚本做四件事（都用 bf16 全精度，不碰 bitsandbytes）：
  1. 检查 safetensors 文件大小与 index 是否一致
  2. 加载模型，检查是否有 nan/异常权重
  3. 喂一句最简单的话，看 logits 是否含 nan
  4. 喂一条真实训练样本，算 loss

用法：
    HF_HUB_OFFLINE=1 python training/diag_nan.py --model /root/autodl-tmp/models/Qwen3.5-4B
"""
from __future__ import annotations

import argparse
import json
import os
import sys

import torch

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import sft as S  # noqa: E402


def check_files(model_path: str) -> None:
    print("=== 1. 文件检查 ===")
    idx_path = os.path.join(model_path, "model.safetensors.index.json")
    if not os.path.exists(idx_path):
        print("  没有 index.json，跳过")
        return
    idx = json.load(open(idx_path, encoding="utf-8"))
    exp = {}
    for name, shard in idx["weight_map"].items():
        exp[shard] = exp.get(shard, 0) + 1
    for shard, cnt in sorted(exp.items()):
        p = os.path.join(model_path, shard)
        if not os.path.exists(p):
            print(f"  !! 缺失 {shard}")
            continue
        gb = os.path.getsize(p) / 1024**3
        print(f"  {shard:<48} {gb:6.2f} GB  {cnt} 个张量")
    print(f"  index 里共 {len(idx['weight_map'])} 个张量")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--model", required=True)
    ap.add_argument("--data", default="")
    args = ap.parse_args()

    check_files(args.model)

    print("\n=== 2. 加载模型（bf16，不用 4bit）===")
    model = S.load_base(args.model, quant=False)
    model.eval()

    bad = []
    for name, p in model.named_parameters():
        if torch.isnan(p).any() or torch.isinf(p).any():
            bad.append(name)
    print(f"  含 nan/inf 的权重: {len(bad)} 个" + (f" 例: {bad[:3]}" if bad else ""))

    print("\n=== 3. 简单前向 ===")
    tok = S.AutoTokenizer.from_pretrained(args.model)
    enc = tok("The quick brown fox", return_tensors="pt").to(0)
    with torch.no_grad():
        out = model(**enc)
    lg = out.logits
    print(f"  logits shape {tuple(lg.shape)}  dtype {lg.dtype}")
    print(f"  min {lg.min().item():.4f}  max {lg.max().item():.4f}  nan {int(torch.isnan(lg).sum())}")

    if args.data and os.path.exists(args.data):
        print("\n=== 4. 真实样本 loss（bs=1）===")
        recs = [json.loads(l) for l in open(args.data, encoding="utf-8") if l.strip()]
        rec = recs[0]
        text = tok.apply_chat_template(rec["messages"], tokenize=False, add_generation_prompt=False)
        ids, labels = S.build_labels(text, rec["messages"], tok)
        print(f"  token {len(ids)}，有效 label {sum(1 for x in labels if x != -100)}")
        batch = {
            "input_ids": torch.tensor([ids], device=0),
            "labels": torch.tensor([labels], device=0),
            "attention_mask": torch.ones(1, len(ids), dtype=torch.long, device=0),
        }
        with torch.no_grad():
            out = model(**batch)
        print(f"  loss = {out.loss.item()}")
        if out.logits is not None:
            lg = out.logits
            print(f"  logits nan {int(torch.isnan(lg).sum())}  min {lg.min().item():.4f}  max {lg.max().item():.4f}")

    print(f"\n显存峰值 {torch.cuda.max_memory_allocated()/1024**3:.2f} GB")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
