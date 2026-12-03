#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
training/diag_layer.py —— 逐层定位 nan 来源

已知：模型权重 0 个 nan（已校验），文件字节数与正常机器完全一致，
但 4 个 token 的输入在第 3 步就吐出 24.8 万个 nan。

本脚本沿 forward 路径逐段检查：
    embeddings -> 每一层 transformer -> final norm -> lm_head
找出第一个出现 nan 的位置，同时对比 eager 注意力与 fp32。

用法：
    HF_HUB_OFFLINE=1 python training/diag_layer.py --model /root/autodl-tmp/models/Qwen3.5-4B
    HF_HUB_OFFLINE=1 python training/diag_layer.py --model ... --attn eager
"""
from __future__ import annotations

import argparse
import os
import sys

import torch

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import sft as S  # noqa: E402


def stat(name: str, t) -> bool:
    """打印张量的 nan 情况，返回是否含 nan"""
    if t is None:
        print(f"  {name:<26} None")
        return False
    t32 = t.float()
    n_nan = int(torch.isnan(t32).sum())
    n_all = t32.numel()
    has = n_nan > 0
    mx = t32.abs().max().item() if n_all else 0.0
    flag = "  <-- NaN" if has else ""
    print(f"  {name:<26} shape {str(tuple(t.shape)):<18} nan {n_nan:>10}/{n_all:<10} "
          f"max|.| {mx:8.3f}{flag}")
    return has


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--model", required=True)
    ap.add_argument("--text", default="The quick brown fox")
    ap.add_argument("--attn", default="", help="留空用默认；可选 eager / sdpa")
    ap.add_argument("--dtype", default="bf16", choices=["bf16", "fp32"])
    args = ap.parse_args()

    dtype = torch.bfloat16 if args.dtype == "bf16" else torch.float32
    print(f"=== dtype={args.dtype}  attn={args.attn or '默认'} ===")

    # 走 sft.load_base 以保证与训练完全一致的加载路径
    model = S.load_base(args.model, dtype=dtype, quant=False)
    if args.attn:
        # 重新按指定 attn 实现加载
        import transformers as T
        cls = getattr(T, "Qwen3_5ForConditionalGeneration", None)
        model = cls.from_pretrained(args.model, torch_dtype=dtype, device_map={"": 0},
                                    use_kernels=False, attn_implementation=args.attn)
    model.eval()
    print(f"  实际 attn 实现: {getattr(model.config, '_attn_implementation', 'unknown')}")

    tok = S.AutoTokenizer.from_pretrained(args.model)
    enc = tok(args.text, return_tensors="pt").to(0)
    print(f"  输入 token: {enc['input_ids'].tolist()}")

    with torch.no_grad():
        out = model(**enc, output_hidden_states=True)

    print("\n--- 逐层检查 ---")
    hs = out.hidden_states
    first_bad = None
    for i, h in enumerate(hs):
        name = "embedding(输入)" if i == 0 else (
            f"final_norm" if i == len(hs) - 1 else f"layer {i-1}")
        if stat(name, h) and first_bad is None:
            first_bad = i
    stat("lm_head(logits)", out.logits)

    print("\n--- 结论 ---")
    if first_bad is None:
        print("  隐藏层全部正常，nan 只出现在 lm_head 之后 —— 检查 lm_head 权重/dtype")
    elif first_bad == 0:
        print("  第一层（embedding）就已经是 nan —— 词嵌入或位置编码的问题")
    else:
        print(f"  nan 首次出现在 {first_bad - 1} 号 layer 的输出"
              f" —— 该层的注意力或 MLP 数值溢出")
        print("  建议下一步：--attn eager 再跑一次，或用 --dtype fp32 排除精度问题")

    print(f"\n显存峰值 {torch.cuda.max_memory_allocated()/1024**3:.2f} GB")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
