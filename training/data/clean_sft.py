#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
training/data/clean_sft.py —— SFT 训练集清洗

两类问题（QA 实测）：
  1. 坏样本 140 条：46 条只有 finish（没有任何工具动作）、94 条对明确请求却以 ask_user 收尾
  2. prompt 高度重复：3,517 种 prompt 铺到 18,872 条，最多一句「有到期的卡片吗」重复 464 次
     —— 无词模板（review/report）没有词可换，重复度天然高。这类重复会让模型过拟合到
     具体字符串上，而评测用的是另外 157 种说法，分数不迁移。

用法：
    python training/data/clean_sft.py                     # 生成 sft.clean.jsonl
    python training/data/clean_sft.py --cap 20            # 每个 prompt 最多保留 N 条
"""
from __future__ import annotations

import argparse
import json
import os
import random
from collections import Counter, defaultdict

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
SRC = os.path.join(ROOT, "training", "data", "sft.jsonl")
DST = os.path.join(ROOT, "training", "data", "sft.clean.jsonl")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--src", default=SRC, help="逗号分隔可传多个文件")
    ap.add_argument("--dst", default=DST)
    ap.add_argument("--cap", type=int, default=60, help="同一个 prompt 最多保留几条")
    ap.add_argument("--seed", type=int, default=42)
    args = ap.parse_args()

    rows = []
    for path in [x.strip() for x in args.src.split(",") if x.strip()]:
        part = [json.loads(l) for l in open(path, encoding="utf-8") if l.strip()]
        print(f"  读入 {len(part):>6} 条 <- {os.path.basename(path)}")
        rows.extend(part)
    n0 = len(rows)

    # ---- 1) 去掉坏样本 ----
    def bad(r):
        meta = r["meta"]
        if meta.get("kind") == "content":        # 内容生成没有工具，单独一类
            return None
        tools = meta.get("tools") or []
        # 意图不明时 [ask_user] 就是正解：基座本来会反问，砍掉会把已有能力训没。
        # 但普通任务上反问是错的（教师偶尔多此一举），这种要丢。
        if tools == ["ask_user"]:
            return None if meta.get("intent") == "clarify" else "wrong_ask"
        if len(tools) < 2:                       # 只有 finish，什么工具都没调
            return "single_step"
        if tools[-1] == "ask_user":              # 有工具动作却用反问收尾，这不是完整轨迹
            return "ask_user"
        return None

    reasons = Counter()
    kept = []
    for r in rows:
        why = bad(r)
        if why:
            reasons[why] += 1
        else:
            kept.append(r)
    print(f"[1] 过滤坏样本 {sum(reasons.values())} 条 {dict(reasons)}，剩 {len(kept)}")

    # ---- 2) 限制同一 prompt 的重复次数 ----
    rng = random.Random(args.seed)
    groups = defaultdict(list)
    for r in kept:
        m = r["meta"]
        key = f"content::{m['word']}::{m.get('level','')}" if m.get("kind") == "content" \
            else m["text"]
        groups[key].append(r)
    out, dropped = [], 0
    for text, items in groups.items():
        if len(items) > args.cap:
            rng.shuffle(items)
            out.extend(items[: args.cap])
            dropped += len(items) - args.cap
        else:
            out.extend(items)
    rng.shuffle(out)
    print(f"[2] 限流（每 prompt ≤{args.cap}）丢弃 {dropped} 条，剩 {len(out)}")

    with open(args.dst, "w", encoding="utf-8") as f:
        for r in out:
            f.write(json.dumps(r, ensure_ascii=False) + "\n")

    # ---- 3) 回读统计 ----
    back = [json.loads(l) for l in open(args.dst, encoding="utf-8") if l.strip()]
    intents = Counter(r["meta"]["intent"] for r in back)
    steps = Counter(len(r["meta"]["tools"]) for r in back)
    prompts = Counter(r["meta"].get("text") or f"content::{r['meta']['word']}" for r in back)
    print(f"\n写出 {len(back)} 条 -> {args.dst}")
    print(f"  intent {dict(intents)}")
    print(f"  步数   {dict(sorted(steps.items()))}")
    print(f"  不同 prompt {len(prompts)} 种，最多重复 {max(prompts.values())} 次")
    print(f"  压缩比 {len(back)/n0*100:.0f}%")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
