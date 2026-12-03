#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
training/data/to_simplified.py —— 把 examples.db 的例句译文统一成简体

背景：Tatoeba 语料来自不同地区，约 44% 的 zh 译文含繁体。产品 UI 是简体，
content 约束里又有「中文」这类可判定条件，繁简混杂会让判定和体验都变含糊。

难点：pairs 表有 UNIQUE(en, zh)。同一句英文的不同繁体写法（如「我們試試看！」与
「我们试试看！」）转成简体后会撞成同一行 —— 所以必须先按 (en, 简体 zh) 去重，
删掉重复行，再更新。删行后 FTS5 外部内容表需要 rebuild。

用法：
    python training/data/to_simplified.py            # 只扫描
    python training/data/to_simplified.py --apply    # 备份 → 去重 → 转换 → 重建 FTS

依赖：opencc-python-reimplemented
注意：scripts/build-examples.js 产出的是原始 Tatoeba 文本，重建 examples.db 后要重跑本脚本。
"""
from __future__ import annotations

import argparse
import os
import shutil
import sqlite3
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
EX = os.path.join(ROOT, "examples.db")
BACKUP = os.path.join(ROOT, "backups", "examples.db.bak")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--db", default=EX)
    args = ap.parse_args()

    try:
        import opencc
    except ImportError:
        print("缺少 opencc：pip install opencc-python-reimplemented", file=sys.stderr)
        return 2
    if not os.path.exists(args.db):
        print(f"找不到 {args.db}", file=sys.stderr)
        return 1

    cc = opencc.OpenCC("t2s")
    con = sqlite3.connect(args.db)
    con.execute("PRAGMA foreign_keys = OFF")

    rows = con.execute("SELECT id, en, zh FROM pairs").fetchall()
    total = len(rows)
    trad = [(i, en, zh) for i, en, zh in rows if zh and cc.convert(zh) != zh]
    print(f"[scan] 总 {total} 条，含繁体 {len(trad)} 条 ({len(trad)*100/max(1,total):.1f}%)")

    if not trad:
        con.close()
        print("已经是全简体，无需处理")
        return 0
    if not args.apply:
        con.close()
        print("（未加 --apply，仅扫描）")
        return 0

    # 预测撞车：转换后 (en, zh) 是否与已有行或彼此重复
    existing = {(en, zh) for i, en, zh in rows if i not in {t[0] for t in trad}}
    keep, dup_ids = [], []
    for i, en, zh in trad:
        new = cc.convert(zh)
        key = (en, new)
        if key in existing:
            dup_ids.append(i)
        else:
            existing.add(key)
            keep.append((new, i))

    print(f"[plan] 更新 {len(keep)} 条，删除转换后重复 {len(dup_ids)} 条")

    os.makedirs(os.path.dirname(BACKUP), exist_ok=True)
    if not os.path.exists(BACKUP):
        shutil.copy2(args.db, BACKUP)
        print(f"[backup] {BACKUP}")

    try:
        with con:  # 单事务：要么全成，要么全回滚
            con.executemany("UPDATE pairs SET zh = ? WHERE id = ?", keep)
            if dup_ids:
                con.executemany("DELETE FROM pairs WHERE id = ?", [(i,) for i in dup_ids])
            # FTS5 外部内容表：删行后必须 rebuild，否则索引里有幽灵行
            con.execute("INSERT INTO pairs_fts(pairs_fts) VALUES('rebuild')")
    except sqlite3.Error as e:
        print(f"[fail] {e} —— 已回滚，库未改动", file=sys.stderr)
        con.close()
        return 1

    left = sum(1 for (zh,) in con.execute("SELECT zh FROM pairs") if zh and cc.convert(zh) != zh)
    after = con.execute("SELECT COUNT(*) FROM pairs").fetchone()[0]
    fts = con.execute("SELECT COUNT(*) FROM pairs_fts").fetchone()[0]
    con.close()
    print(f"[done] 剩余繁体 {left} 条；条数 {after}（原 {total}，删重 {total - after}）；FTS {fts} 行")
    ok = left == 0 and after == total - len(dup_ids) and fts == after
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
