#!/usr/bin/env python -u
# -*- coding: utf-8 -*-
"""
training/eval_compare.py —— 把 eval/results 下所有结果汇成一张对照表

用法：
    python training/eval_compare.py
"""
from __future__ import annotations

import glob
import json
import os

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
RES = os.path.join(ROOT, "eval", "results")


def pct(a: int, b: int) -> str:
    return f"{a / b * 100:5.1f}%" if b else "    —"


def main() -> int:
    files = sorted(glob.glob(os.path.join(RES, "*.jsonl")))
    if not files:
        print("eval/results 下没有结果文件")
        return 1

    rows = []
    for path in files:
        route = content = 0
        r_pass = c_pass = 0
        for line in open(path, encoding="utf-8"):
            if not line.strip():
                continue
            r = json.loads(line)
            if r.get("kind") == "route":
                route += 1
                r_pass += bool(r.get("pass"))
            elif r.get("kind") == "content":
                content += 1
                c_pass += bool(r.get("pass"))
        total = route + content
        rows.append({
            "name": os.path.basename(path).replace(".jsonl", ""),
            "route_n": route, "route": r_pass,
            "content_n": content, "content": c_pass,
            "all_n": total, "all": r_pass + c_pass,
        })

    w = max(len(r["name"]) for r in rows) + 2
    print(f"{'结果文件':<{w}}{'route':>14}{'content':>14}{'合计':>14}")
    print("-" * (w + 42))
    for r in rows:
        print(f"{r['name']:<{w}}"
              f"{pct(r['route'], r['route_n']) + f' ({r['route']}/{r['route_n']})':>14}"
              f"{pct(r['content'], r['content_n']) + f' ({r['content']}/{r['content_n']})':>14}"
              f"{pct(r['all'], r['all_n']) + f' ({r['all']}/{r['all_n']})':>14}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
