#!/usr/bin/env python -u
# -*- coding: utf-8 -*-
"""
training/diag_loss.py —— 判定 nan 出在「模型自带 loss」还是「logits 本身」

已知：
  不带 labels 的前向 -> logits 全部干净
  带 labels 的前向   -> out.loss 直接 nan（反向之前就 nan）

本脚本对比三件事：
  1. 带 labels 时 out.logits 是否也 nan
  2. 用同一份 logits 手动算 cross_entropy，看是否有限
  3. 模型 config 里是否有 MTP 开关

用法：
    HF_HUB_OFFLINE=1 python training/diag_loss.py \
        --model /root/autodl-tmp/models/Qwen3.5-4B \
        --data /root/autodl-tmp/sft.clean.jsonl
"""
from __future__ import annotations

import argparse
import json
import os
import sys

import torch
import torch.nn.functional as F

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import sft as S  # noqa: E402


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--model", required=True)
    ap.add_argument("--data", required=True)
    ap.add_argument("--max-length", type=int, default=1536)
    args = ap.parse_args()

    tok = S.AutoTokenizer.from_pretrained(args.model)
    if tok.pad_token is None:
        tok.pad_token = tok.eos_token

    recs = [json.loads(l) for l in open(args.data, encoding="utf-8") if l.strip()]
    rec = next(r for r in recs if len(r["meta"]["tools"]) >= 2)
    text = tok.apply_chat_template(rec["messages"], tokenize=False, add_generation_prompt=False)
    ids, labels = S.build_labels(text, rec["messages"], tok)
    ids, labels = ids[: args.max_length], labels[: args.max_length]
    print(f"token {len(ids)}，有效 label {sum(1 for x in labels if x != -100)}")

    model = S.load_base(args.model, dtype=torch.float32, quant=False)
    model.eval()

    inp = torch.tensor([ids], device=0)
    lab = torch.tensor([labels], device=0)
    mask = torch.ones(1, len(ids), dtype=torch.long, device=0)

    print("\n=== 1. 不带 labels 的前向 ===")
    with torch.no_grad():
        o1 = model(input_ids=inp, attention_mask=mask)
    print(f"  logits nan {int(torch.isnan(o1.logits).sum())}/{o1.logits.numel()}")
    clean_logits = o1.logits

    print("\n=== 2. 带 labels 的前向 ===")
    with torch.no_grad():
        o2 = model(input_ids=inp, attention_mask=mask, labels=lab)
    print(f"  out.loss = {o2.loss}")
    print(f"  logits nan {int(torch.isnan(o2.logits).sum())}/{o2.logits.numel()}")
    extra = [k for k in dir(o2) if not k.startswith("_") and k not in
             ("logits", "loss", "hidden_states", "attentions", "past_key_values", "to_tuple")]
    print(f"  输出里还有这些字段: {extra}")

    print("\n=== 3. 手动用干净 logits 算 cross_entropy ===")
    sl = clean_logits[..., :-1, :].float().reshape(-1, clean_logits.size(-1))
    tl = lab[..., 1:].reshape(-1)
    loss_manual = F.cross_entropy(sl, tl, ignore_index=-100)
    print(f"  手动 loss = {loss_manual.item():.4f}"
          + ("  <-- 也是 nan!" if loss_manual.item() != loss_manual.item() else "  <-- 正常"))

    print("\n=== 4. config 里的 MTP 相关字段 ===")
    for k, v in vars(model.config).items():
        if "mtp" in k.lower() or "num_nextn" in k.lower():
            print(f"  {k} = {v}")
    mtp_mod = getattr(getattr(model, "model", model), "mtp", None)
    print(f"  model.mtp 模块: {type(mtp_mod).__name__ if mtp_mod is not None else 'None'}")

    print("\n=== 结论 ===")
    if loss_manual.item() == loss_manual.item() and o2.loss.item() != o2.loss.item():
        print("  logits 正常、手动 CE 正常，但模型自带 loss 是 nan")
        print("  -> 训练时绕开模型自带 loss，自己用 logits 算交叉熵即可修好")
    elif loss_manual.item() != loss_manual.item():
        print("  logits 干净但手动 CE 也是 nan -> 检查 labels 取值是否超出词表")
        print(f"  labels 最大值 {tl.max().item()}，词表大小 {clean_logits.size(-1)}")

    print(f"\n显存峰值 {torch.cuda.max_memory_allocated()/1024**3:.2f} GB")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
