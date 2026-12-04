#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
training/data/build_sft.py —— 教师蒸馏合成 SFT 轨迹

设计要点
--------
1. 动作格式：assistant 每轮只输出一个 JSON 对象 {"tool": "...", "args": {...}}。
   不依赖任何 tokenizer 的 tool_call 模板，vLLM / transformers / 别的推理栈都能用同一份数据。
2. 观察格式：工具结果以 user 轮传递，前缀「工具返回：」，同样避开对 tool role 的依赖。
3. 系统提示全样本一字不差 —— DeepSeek 的前缀缓存靠它命中，命中价约为未命中的 2%。
4. 指令模板与 eval/gold.jsonl 严格隔离：生成时断言无完全重复、无 13-gram 重叠。
5. 失败注入：一部分任务用拼错词 / 空队列，逼出 found=false / empty=true 的改口行为。

用法
----
    python training/data/build_sft.py --limit 200 --jobs 4     # 试跑 200 条并报账
    python training/data/build_sft.py --limit 200 --dry-run    # 只打印 prompt，不调 API
    python training/data/build_sft.py --n 20000 --jobs 8       # 全量

产出
----
    training/data/sft.jsonl          一行一条轨迹（messages + meta）
    training/data/sft_stats.json     条数 / token / 费用 / 失败分布
"""
from __future__ import annotations

import argparse
import json
import os
import random
import re
import sqlite3
import sys
import time
import threading
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
TOOLS_JSON = os.path.join(ROOT, "eval", "tools.json")
GOLD = os.path.join(ROOT, "eval", "gold.jsonl")
SEED = os.path.join(ROOT, "eval", "seed.jsonl")
WORDS = os.path.join(ROOT, "eval", "words.jsonl")
DICT_DB = os.path.join(ROOT, "stardict.db")
EX_DB = os.path.join(ROOT, "examples.db")
OUT = os.path.join(ROOT, "training", "data", "sft.jsonl")
STATS = os.path.join(ROOT, "training", "data", "sft_stats.json")

BASE = "https://api.deepseek.com/v1"

# ---------- 定价（USD / 1M token，deepseek-flash）----------
PRICE = {
    "hit":  {"off": 0.003, "peak": 0.006},
    "miss": {"off": 0.15,  "peak": 0.30},
    "out":  {"off": 0.60,  "peak": 1.20},
}
USD2CNY = 7.2


def is_peak(ts: float | None = None) -> bool:
    """高峰：周一至周五 01:00-04:00、06:00-10:00 UTC（中国节假日除外，这里不判定）"""
    t = datetime.fromtimestamp(ts or time.time(), tz=timezone.utc)
    if t.weekday() >= 5:
        return False
    h = t.hour
    return (1 <= h < 4) or (6 <= h < 10)


def price_of(usage: dict, peak: bool) -> dict:
    hit = usage.get("prompt_cache_hit_tokens", 0) or 0
    miss = usage.get("prompt_cache_miss_tokens", 0) or 0
    if not miss and not hit:                      # 老格式兜底
        miss = usage.get("prompt_tokens", 0) or 0
    out = usage.get("completion_tokens", 0) or 0
    k = "peak" if peak else "off"
    usd = hit / 1e6 * PRICE["hit"][k] + miss / 1e6 * PRICE["miss"][k] + out / 1e6 * PRICE["out"][k]
    return {"hit": hit, "miss": miss, "out": out, "usd": usd}


# ---------- 工具目录（从 tools.json 渲染，唯一真相）----------
TOOLS_DOC = json.load(open(TOOLS_JSON, encoding="utf-8"))
TOOLS = TOOLS_DOC["tools"]
TOOL_NAMES = {t["name"] for t in TOOLS}
TOOL_PARAMS = {t["name"]: set((t.get("params") or {}).keys()) for t in TOOLS}
TOOL_REQUIRED = {t["name"]: {k for k, p in (t.get("params") or {}).items() if p.get("required")}
                 for t in TOOLS}
TOOL_ENUMS = {t["name"]: {k: p["enum"] for k, p in (t.get("params") or {}).items() if p.get("enum")}
              for t in TOOLS}
TOOL_INT = {t["name"]: {k for k, p in (t.get("params") or {}).items() if p.get("type") == "integer"}
            for t in TOOLS}


def render_catalog() -> str:
    lines = []
    for t in TOOLS:
        ps = []
        for k, p in (t.get("params") or {}).items():
            tag = k + ("*" if p.get("required") else "")
            if p.get("enum"):
                tag += "∈" + "/".join(str(x) for x in p["enum"])
            ps.append(tag)
        lines.append(f"- {t['name']}({', '.join(ps)})：{t['description']}")
    return "\n".join(lines)


SYSTEM = (
    "你是「明日记忆」的英语单词学习助手。你通过调用工具来完成任务。\n"
    "\n"
    "输出规范（必须严格遵守）：\n"
    "1. 每一轮只输出一个 JSON 对象，形如 {\"tool\": \"工具名\", \"args\": {参数}}。\n"
    "2. 不要输出任何解释、不要用代码块包裹、不要输出 markdown。\n"
    "3. 一次会话的最后一步必须是 finish，answer 字段写中文答复。\n"
    "\n"
    "行为规则：\n"
    "- 用户只给一个单词时，不要反问，默认走教学。\n"
    "- 只有在「意图和单词都无法识别」或「缺少必填参数」时才可调用 ask_user。\n"
    "- 用户只说了无法判断意图的话（如「呃」「那个」「不太懂」「然后呢」「？」），必须调用 ask_user 问清楚，不要猜意图、不要直接 finish。\n"
    "- fsrs_rate 的 rating 只能是 1/2/3/4 的整数。\n"
    "- 工具返回 found=false 或 empty=true 时，必须如实说明没找到/没有，不得编造内容。\n"
    "- 不要重复调用参数完全相同的工具。\n"
    "- 已经拿到能回答用户的信息时，立刻 finish，不要把每个工具都调一遍。\n"
    "\n"
    "工具选择（严格遵守）：\n"
    "- 只调用回答当前问题所必需的工具；拿到能回答的信息就立刻 finish。\n"
    "- 要口诀、记忆方法、怎么记、辨析区别 -> 用 tutor_content；要词根、构词、拆解 -> 用 etymology。两者都不要先调 dict_lookup。\n"
    "- 查询类请求（意思 / 读音 / 词性 / 复数 / 音标）只调 dict_lookup 一次，不要附加 examples 或 tutor_content。\n"
    "- 复习类请求只调 fsrs_queue 一次；统计类请求只调 user_stats 一次。\n"
    "- fsrs_queue 的 days：今天/现在/待复习 -> 0；明天 -> 1；这周 -> 7。\n"
    "- 用户明确要例句时调 examples，不要顺带调 dict_lookup。\n"
    "\n"
    "可用工具（带 * 为必填参数）：\n"
    f"{render_catalog()}\n"
)


# ---------- 工具环境（与 eval/run.mjs 同逻辑，查询语句一致）----------
class Env:
    def __init__(self):
        self._dict = None
        self._ex = None
        self._lock = threading.Lock()
        self._content_cache: dict[tuple, dict] = {}

    def _d(self):
        with self._lock:
            if self._dict is None:
                self._dict = sqlite3.connect(f"file:{DICT_DB}?mode=ro", uri=True, check_same_thread=False)
            return self._dict

    def _e(self):
        with self._lock:
            if self._ex is None:
                self._ex = sqlite3.connect(f"file:{EX_DB}?mode=ro", uri=True, check_same_thread=False)
            return self._ex

    def dict_lookup(self, args):
        w = str(args.get("word", "")).lower()
        try:
            row = self._d().execute(
                """SELECT word, phonetic, translation, pos, exchange FROM stardict
                   WHERE sw = ? OR word = ?
                   ORDER BY CASE WHEN word = ? THEN 0 ELSE 1 END, collins DESC LIMIT 1""",
                (w, w, w)).fetchone()
        except sqlite3.Error:
            row = None
        if not row:
            return {"found": False}
        return {"found": True, "translation": (row[2] or "")[:220],
                "phonetic": row[1], "pos": row[3], "exchange": row[4]}

    def examples(self, args):
        w = str(args.get("word", "")).lower()
        limit = min(5, int(args.get("limit", 3) or 3))
        try:
            rows = self._e().execute(
                """SELECT DISTINCT p.en, p.zh FROM pairs_fts f JOIN pairs p ON p.id = f.rowid
                   WHERE pairs_fts MATCH ? LIMIT ?""", (f'"{w}"', limit)).fetchall()
        except sqlite3.Error:
            rows = []
        return {"items": [{"en": a, "zh": b} for a, b in rows], "count": len(rows)}

    def run(self, name: str, args: dict, content_fn=None):
        if name == "dict_lookup":
            return self.dict_lookup(args)
        if name == "examples":
            return self.examples(args)
        if name == "fsrs_queue":
            days = int(args.get("days", 0) or 0)
            if days >= 30:
                return {"items": [], "count": 0, "empty": True}
            return {"items": [{"word": "crucial", "retrievability": 0.82,
                               "elapsedDays": 3, "due": "2026-12-05"}],
                    "count": 1, "empty": False}
        if name == "fsrs_rate":
            return {"nextDue": "2026-12-08", "stability": 4.2, "intervalDays": 3}
        if name == "user_stats":
            return {"totalReviews": 128, "accuracy": 0.81, "wordsLearned": 46,
                    "streakDays": 7, "byRating": {"1": 9, "2": 21, "3": 63, "4": 35}}
        if name in ("tutor_content", "etymology"):
            # 真实产品里这两个工具本身就是 LLM 生成的，这里让教师扮演工具
            key = (name, str(args.get("word", "")).lower(), str(args.get("level", "")))
            with self._lock:
                if key in self._content_cache:
                    return self._content_cache[key]
            payload = content_fn(name, args) if content_fn else {"found": True}
            with self._lock:
                self._content_cache[key] = payload
            return payload
        return {"error": f"unknown tool {name}"}


# ---------- 教师 ----------
class Teacher:
    def __init__(self, key: str, model: str, timeout: int = 90):
        self.key, self.model, self.timeout = key, model, timeout
        self.lock = threading.Lock()
        self.calls = 0
        self.usage = []

    def chat(self, messages: list, max_tokens: int = 700) -> str:
        body = {
            "model": self.model,
            "messages": messages,
            "thinking": {"type": "disabled"},
            "temperature": 0,
            "max_tokens": max_tokens,
        }
        for attempt in range(4):
            try:
                req = urllib.request.Request(
                    f"{BASE}/chat/completions",
                    data=json.dumps(body).encode(),
                    headers={"Content-Type": "application/json",
                             "Authorization": f"Bearer {self.key}"},
                    method="POST")
                with urllib.request.urlopen(req, timeout=self.timeout) as r:
                    data = json.load(r)
                with self.lock:
                    self.calls += 1
                    self.usage.append(data.get("usage") or {})
                return (data["choices"][0]["message"].get("content") or "").strip()
            except urllib.error.HTTPError as e:
                if e.code in (429, 500, 502, 503, 504) and attempt < 3:
                    time.sleep(1.5 * (attempt + 1))
                    continue
                raise
            except Exception:
                if attempt < 3:
                    time.sleep(1.5 * (attempt + 1))
                    continue
                raise
        return ""


def extract_json_any(text: str) -> dict | None:
    """通用 JSON 提取：不要求 tool/name 字段（内容生成用）"""
    if not text:
        return None
    fence = re.search(r"```(?:json)?\s*([\s\S]*?)```", text)
    cands = [fence.group(1).strip()] if fence else []
    cands.append(text.strip())
    a, b = text.find("{"), text.rfind("}")
    if a >= 0 and b > a:
        cands.append(text[a:b + 1])
    for c in cands:
        try:
            o = json.loads(c)
        except Exception:
            continue
        if isinstance(o, dict):
            return o
    return None


def extract_json(text: str) -> dict | None:
    if not text:
        return None
    fence = re.search(r"```(?:json)?\s*([\s\S]*?)```", text)
    cands = [fence.group(1).strip()] if fence else []
    cands.append(text.strip())
    a, b = text.find("{"), text.rfind("}")
    if a >= 0 and b > a:
        cands.append(text[a:b + 1])
    for c in cands:
        try:
            o = json.loads(c)
        except Exception:
            continue
        if isinstance(o, dict) and (o.get("tool") or o.get("name")):
            return o
    return None


def validate_action(obj: dict) -> tuple[bool, str, dict]:
    name = obj.get("tool") or obj.get("name")
    args = obj.get("args")
    if args is None:
        args = obj.get("arguments")
    if args is None:
        # 教师偶尔把参数平铺在顶层（{"tool":"finish","answer":"..."}）
        args = {k: v for k, v in obj.items() if k not in ("tool", "name", "args", "arguments")}
    if not isinstance(args, dict):
        return False, "args 必须是对象", {}
    if name not in TOOL_NAMES:
        return False, f"未知工具 {name}（可用：{', '.join(sorted(TOOL_NAMES))}）", {}
    extra = set(args) - TOOL_PARAMS[name]
    if extra:
        return False, f"{name} 没有这些参数：{', '.join(sorted(extra))}", {}
    miss = {k for k in TOOL_REQUIRED[name] if k not in args}
    if miss:
        return False, f"{name} 缺少必填参数：{', '.join(sorted(miss))}", {}
    for k, allowed in TOOL_ENUMS[name].items():
        if k in args and args[k] not in allowed:
            return False, f"{name}.{k} 只能是 {allowed}，收到 {args[k]!r}", {}
    for k in TOOL_INT[name]:
        if k in args and not isinstance(args[k], int):
            return False, f"{name}.{k} 必须是整数", {}
    return True, "", {"tool": name, "args": args}


# ---------- 指令模板（与 gold 隔离）----------
# 刻意使用跟 eval/gold.jsonl 不同的说法：gold 走「X 啥意思 / 帮我讲讲 X / 考我 X」这一族，
# 这里换成更口语、更省略、更书面混杂的另一族。
POOLS = {
    "lookup": ["{w} 是什么意思", "帮我查查 {w}", "{w} 这个词怎么念", "想确认下 {w} 的词性",
               "{w} 中文是啥", "{w} 有几个意思", "字典里 {w} 怎么写的", "顺便看下 {w}",
               "{w} 有没有例句", "给我两个 {w} 的例句", "{w} 的例句来几条"],
    "learn": ["{w} 死活记不住", "给 {w} 编个口诀", "{w} 的构词法是什么",
              "怎么才能把 {w} 记住", "{w} 有没有记忆点", "讲解一下 {w} 吧",
              "对 {w} 完全没感觉", "{w} 拆开来是什么意思"],
    "review": ["看看我现在要复习什么", "有到期的卡片吗", "今天有多少要过的",
               "复习列表给我", "接下来该刷哪些词", "这周还有多少要复习的",
               "到期的有多少个", "queue 里有什么", "今天要背哪些词", "有没有该复习的了",
               "我的卡片什么时候到期", "今天要过几轮", "现在开始复习吧",
               "把今天到期的词列出来", "明天要复习的词多吗", "我这周还有多少卡片",
               "复习任务重不重", "今天该刷哪几个词", "帮我排一下今天的复习",
               "还有没过的词吗", "这周还剩多少要过的", "我积压了多少没复习的",
               "今天复习量大概多少", "哪些词今天必须过一遍",
               "今天该复习哪些词", "明天要背哪些词", "这周还有哪些词要过",
               "明天有哪些词到期", "今天到期的词有哪些", "这周该复习的总共有多少",
               "复习一下 {w}", "{w} 该复习了吗", "{w} 现在复习合适吗",
               "把 {w} 放进复习队列", "今天先复习 {w}", "复习清单里有没有 {w}"],
    "assess": ["刚才 {w} 没想起来", "{w} 我一点印象都没有", "{w} 我心里没底",
               "测一下 {w}，我给 2 分", "{w} 我拿不准", "再考我一次 {w}",
               "{w} 好像忘了", "{w} 我特别熟"],
    "report": ["看看我的学习数据", "我最近状态怎么样", "正确率有多少",
               "打卡断过吗", "我的进度如何", "统计一下这周的情况",
               "背了多少词了", "我的错误率是多少", "我这周表现如何",
               "我的学习曲线怎么样", "统计一下我的正确率", "打卡记录给我看看",
               "我这周比上周好吗", "我一共学了多少词", "我的复习准确率有多少",
               "最近七天的学习情况", "这个月的打卡情况", "平均每天学几个词",
               "我今天学了多久", "帮我出个学习报告", "我哪类词最弱",
               "我的坚持天数有多少", "今天学了几个新词", "这周的复习完成率多少",
               "我的词汇量变化趋势"],
}
# assess 里没带分数的几条：由生成器补 rating
ASSESS_UNRATED = {"刚才 {w} 没想起来": 1, "{w} 我一点印象都没有": 1, "{w} 我心里没底": 2,
                  "{w} 我拿不准": 2, "再考我一次 {w}": 3, "{w} 好像忘了": 1, "{w} 我特别熟": 4}

# 注意：这些字符串必须与 eval/gold.jsonl 的 clarify 用例不同，
# 否则蒸馏数据会直接泄漏评测集（build_sft 的隔离断言会拦住）
CLARIFY = ["嗯？", "你说啥", "没听清", "那个……", "然后", "继续吧", "怎么弄", "？",
           "什么", "啊", "你说什么", "嗯嗯", "啥", "哦", "emmm", "等下",
           "不知道", "再说一遍", "？？？", "怎么整", "哈？", "咦"]

# review 模板里的时间词决定 fsrs_queue 的 days，必须与 gold 的语义一致
REVIEW_DAYS = {
    "今天该复习哪些词": 0, "今天到期的词有哪些": 0, "看看我现在要复习什么": 0,
    "有到期的卡片吗": 0, "今天有多少要过的": 0, "复习列表给我": 0,
    "接下来该刷哪些词": 0, "到期的有多少个": 0, "queue 里有什么": 0,
    "今天要背哪些词": 0, "有没有该复习的了": 0, "今天要过几轮": 0,
    "现在开始复习吧": 0, "把今天到期的词列出来": 0, "今天该刷哪几个词": 0,
    "帮我排一下今天的复习": 0, "还有没过的词吗": 0, "今天复习量大概多少": 0,
    "哪些词今天必须过一遍": 0, "我积压了多少没复习的": 0, "我的卡片什么时候到期": 0,
    "明天要背哪些词": 1, "明天有哪些词到期": 1, "明天要复习的词多吗": 1,
    "这周还有多少要复习的": 7, "这周还有哪些词要过": 7,
    "这周该复习的总共有多少": 7, "这周还剩多少要过的": 7, "我这周还有多少卡片": 7,
}

# 内容生成（content 任务）用的 system 提示，必须与 eval/run.mjs 的 contentMessages 一致
CONTENT_SYSTEM = "你是英语教学卡片生成器。只输出一个 JSON 对象，不要任何解释或代码块标记。"
CONTENT_RATE = 0.12     # 约 12% 的样本是内容生成
CLARIFY_RATE = 0.06     # 约 6% 是意图不明、必须反问

# 多步任务：(模板, 期望的工具序列)。用户一句话里有两件事，必须串两次工具。
# 与 eval/gold.jsonl 的 multi_step 说法刻意不同，跑的时候有隔离断言兜底。
MULTI_POOL = [
    ("{w} 什么意思，再给我两个例句", ["dict_lookup", "examples", "finish"]),
    ("查查 {w}，顺便拆一下词根", ["dict_lookup", "etymology", "finish"]),
    ("{w} 怎么念，再讲讲怎么记", ["dict_lookup", "tutor_content", "finish"]),
    ("{w} 的释义和例句一起给我", ["dict_lookup", "examples", "finish"]),
    ("先看下我的复习队列，再挑一个词讲讲", ["fsrs_queue", "tutor_content", "finish"]),
    ("统计一下这周的情况，再告诉我该复习啥", ["user_stats", "fsrs_queue", "finish"]),
    ("考我 {w}，然后看下我的正确率", ["fsrs_rate", "user_stats", "finish"]),
    ("{w} 记不住，先给词根再给口诀", ["etymology", "tutor_content", "finish"]),
]
MULTI_RATE = 0.15   # 约 15% 的任务是多步


# ---------- 语料隔离检查 ----------
def load_texts(path):
    out = []
    if os.path.exists(path):
        for line in open(path, encoding="utf-8"):
            line = line.strip()
            if not line:
                continue
            o = json.loads(line)
            if o.get("text"):
                out.append(o["text"])
    return out


def norm(s: str) -> str:
    return re.sub(r"[\s\W_]+", "", s.lower())


def grams(s: str, n=13):
    t = norm(s)
    return {t[i:i + n] for i in range(max(0, len(t) - n + 1))}


class Isolation:
    def __init__(self):
        banned = load_texts(GOLD) + load_texts(SEED)
        self.exact = set(banned)
        self.grams = set()
        for t in banned:
            self.grams |= grams(t)

    def check(self, text: str) -> str | None:
        if text in self.exact:
            return "与 gold/seed 完全重复"
        if grams(text) & self.grams:
            return "与 gold/seed 13-gram 重叠"
        return None


# ---------- 单条轨迹 ----------
def build_task(rng, words, env: Env, only=None):
    if only:
        intent = rng.choice(only)
    else:
        intent = rng.choices(list(POOLS), weights=[30, 30, 20, 15, 5])[0]
    tpl = rng.choice(POOLS[intent])
    word = rng.choice(words)["word"]
    text = tpl.format(w=word)
    # assess 里有些说法不含分数（「我心里没底」），不给分数模型就无从填 rating，
    # 只能当成教学请求。这里把分数显式补进句子，让 fsrs_rate 成为唯一正解。
    if intent == "assess" and tpl in ASSESS_UNRATED and not any(ch.isdigit() for ch in text):
        text = f"{text}，我给 {ASSESS_UNRATED[tpl]} 分"

    inj = rng.random()
    typo = None
    if inj < 0.10:                                  # 10% 拼错 → found=false
        i = rng.randrange(1, max(2, len(word) - 1))
        typo = word[:i] + word[i + 1:]
        text = text.replace(word, typo)
        word = typo
    days = None
    if intent == "review" and rng.random() < 0.15:   # 15% 空队列
        days = 30

    # 意图完全无法判断 -> 必须 ask_user（基座本来会反问，之前被我们洗干净了）
    if rng.random() < CLARIFY_RATE:
        ctext = rng.choice(CLARIFY)
        return {"intent": "clarify", "tpl": ctext, "text": ctext, "word": "",
                "typo": None, "days": None, "expect_tools": ["ask_user"]}

    # 内容生成任务：不在工具循环里，直接产出一张教学卡片
    if rng.random() < CONTENT_RATE:
        level = rng.choice(["A1", "A2", "B1", "B2", "C1", "C2"])
        return {"intent": "content", "kind": "content", "tpl": "", "text": "",
                "word": word, "level": level, "typo": None, "days": None,
                "expect_tools": None}

    # 多步任务：一句话两件事，期望工具序列固定
    expect_tools = None
    if rng.random() < MULTI_RATE:
        mtpl, mtools = rng.choice(MULTI_POOL)
        mtext = mtpl.format(w=word) if "{w}" in mtpl else mtpl
        if "assess" in mtpl or "考我" in mtpl:
            mtext = f"{mtext}，我给 {rng.choice([1, 2, 3, 4])} 分"
        expect_tools = list(mtools)
        return {"intent": "multi", "tpl": mtpl, "text": mtext, "word": word,
                "typo": None, "days": days, "expect_tools": expect_tools}

    return {"intent": intent, "tpl": tpl, "text": text, "word": word,
            "typo": typo, "days": days, "expect_tools": expect_tools,
            "expect_days": REVIEW_DAYS.get(tpl) if intent == "review" else None}


def expected_first_tool(intent, tpl):
    if intent == "lookup":
        return "dict_lookup"
    if intent == "learn":
        return "etymology" if ("词根" in tpl or "构词" in tpl or "拆" in tpl) else "tutor_content"
    if intent == "review":
        return "fsrs_queue"
    if intent == "assess":
        return "fsrs_rate"
    if intent == "report":
        return "user_stats"
    return "ask_user"


CONTENT_SPEC = next(t for t in TOOLS if t["name"] == "tutor_content")["description"]


def content_prompt(word: str, level: str) -> str:
    """逐字复刻 eval/run.mjs 的 contentMessages，保证训练/评测提示一致"""
    skeleton = json.dumps({"mnemonic": "", "wordRoot": "",
                           "sceneExamples": [{"en": "", "zh": "", "scene": ""}],
                           "confusable": ""}, ensure_ascii=False, indent=2)
    return "\n".join([
        f"单词：{word}",
        f"用户 CEFR 水平：{level}",
        "请按下面的结构输出（字段含义见后）：",
        skeleton,
        f"字段说明：{CONTENT_SPEC}",
    ])


def validate_card(card: dict, word: str) -> str | None:
    """按 eval 的 checkConstraints 口径校验，不合格的直接丢掉，不进训练集"""
    if not isinstance(card, dict):
        return "not_dict"
    seg = card.get("sceneExamples")
    if not isinstance(seg, list):
        return "no_sceneExamples"
    if len(seg) != 3:
        return f"scene_len={len(seg)}"
    w = word.lower()
    for e in seg:
        if not isinstance(e, dict):
            return "bad_item"
        en = str(e.get("en", "")).lower()
        if w not in en:
            return f"missing_word:{en[:24]}"
        if not (e.get("en") and e.get("zh") and e.get("scene")):
            return "empty_field"
    mn = str(card.get("mnemonic", ""))
    if not re.search(r"[\u4e00-\u9fff]", mn):
        return "mnemonic_no_cjk"
    if re.search(r"(?:[A-Za-z]{3,}\s+){3,}", mn):
        return "mnemonic_has_english"
    return None


def run_content(task, teacher: Teacher):
    """内容生成任务：一次调用产出卡片，不合规重试最多 3 次"""
    word, level = task["word"], task["level"]
    msgs = [{"role": "system", "content": CONTENT_SYSTEM},
            {"role": "user", "content": content_prompt(word, level)}]
    why = "unparseable"
    for attempt in range(3):
        try:
            raw = teacher.chat(msgs, max_tokens=800)
        except Exception as e:                       # noqa: BLE001
            return None, f"teacher_error:{type(e).__name__}"
        card = extract_json_any(raw)
        why = "unparseable" if card is None else validate_card(card, word)
        if why is None:
            rec = {
                "messages": msgs + [{"role": "assistant",
                                     "content": json.dumps(card, ensure_ascii=False)}],
                "meta": {"intent": "content", "kind": "content", "word": word,
                         "level": level, "tools": [], "n_steps": 0,
                         "teacher": teacher.model, "data_version": "sft-v2"},
            }
            return rec, None
    return None, f"content_invalid:{why}"


def run_one(task, teacher: Teacher, env: Env, max_steps=8):
    if task.get("kind") == "content":
        return run_content(task, teacher)

    messages = [{"role": "system", "content": SYSTEM},
                {"role": "user", "content": task["text"]}]
    turns = []
    used = []
    actions = []
    seen_calls = set()
    for step in range(max_steps):
        try:
            raw = teacher.chat(messages + turns)   # 必须带上历史，否则模型每轮都从零开始
        except Exception as e:                       # noqa: BLE001
            return None, f"teacher_error:{type(e).__name__}"
        obj = extract_json(raw)
        if obj is None:
            return None, "unparseable"
        ok, why, act = validate_action(obj)
        if not ok:
            return None, f"invalid_action:{why}"
        key_call = (act["tool"], json.dumps(act["args"], sort_keys=True, ensure_ascii=False))
        if key_call in seen_calls and act["tool"] not in ("finish", "ask_user"):
            # 已经用同样参数调过一次了：提示它收尾，而不是让它空转到步数上限
            turns.append({"role": "assistant", "content": json.dumps(act, ensure_ascii=False)})
            turns.append({"role": "user",
                          "content": "（提示）这个工具和参数已经调用过了，请直接 finish，或换一个不同的动作。"})
            used.append(act["tool"])
            continue
        seen_calls.add(key_call)
        turns.append({"role": "assistant", "content": json.dumps(act, ensure_ascii=False)})
        used.append(act["tool"])
        actions.append(act)
        if act["tool"] in ("finish", "ask_user"):
            break
        args = dict(act["args"])
        # 空队列注入：只在环境侧生效，不改写模型的动作
        if act["tool"] == "fsrs_queue" and task["days"] is not None:
            args.setdefault("days", task["days"])
        obs = env.run(act["tool"], args,
                      content_fn=lambda n, a: content_payload(n, a, teacher))
        turns.append({"role": "user", "content": "工具返回：" + json.dumps(obs, ensure_ascii=False)})
    else:
        return None, "too_many_steps"

    if used and used[-1] not in ("finish", "ask_user"):
        return None, "no_finish"
    # 多步任务：必须真的按期望序列走完，否则这条数据对「多步规划」是负样本
    exp_tools = task.get("expect_tools")
    if exp_tools and used != exp_tools:
        return None, f"multi_mismatch:{used}"

    # review：今天->0、明天->1、这周->7。教师给错了就丢弃，不能把错样本喂进去
    exp_days = task.get("expect_days")
    if exp_days is not None:
        q = next((a for a in actions if a["tool"] == "fsrs_queue"), None)
        if q is None:
            return None, "review_no_queue"
        if q["args"].get("days") != exp_days:
            return None, f"review_days:{q['args'].get('days')}!={exp_days}"

    # learn：口诀类必须 tutor_content，词根类必须 etymology
    if task["intent"] == "learn":
        want = expected_first_tool("learn", task["tpl"])
        if used[0] != want:
            return None, f"learn_tool:{used[0]}!={want}"
    first = used[0] if used else None
    if first is None:
        return None, "empty_trajectory"
    rec = {
        "messages": messages + turns,
        "meta": {
            "intent": task["intent"], "word": task["word"], "text": task["text"],
            "tools": used, "n_steps": len(used),
            "typo": bool(task["typo"]), "empty_queue": task["days"] == 30,
            "expect_tools": task.get("expect_tools"),
            "expect_days": task.get("expect_days"),
            "kind": task.get("kind", "route"),
            "teacher": teacher.model, "data_version": "sft-v1",
        },
    }
    return rec, None


def content_payload(name: str, args: dict, teacher: Teacher):
    """让教师扮演 tutor_content / etymology 这两个「本身就是 LLM」的工具"""
    word = str(args.get("word", ""))
    level = str(args.get("level", "B1"))
    if name == "etymology":
        prompt = (f"拆解英文单词 {word} 的词根词缀，只输出 JSON："
                  f'{{"found": true, "parts": [{{"part": "...", "meaning": "..."}}], "hint": "一句中文联想"}}')
    else:
        prompt = (f"为英文单词 {word}（CEFR {level}）生成教学卡片，只输出 JSON："
                  '{"cached": false, "mnemonic": "中文口诀", "wordRoot": "中文词根说明", '
                  '"sceneExamples": [{"en": "...", "zh": "...", "scene": "..."}], "confusable": "中文易混辨析"}')
    try:
        raw = teacher.chat([{"role": "system", "content": "只输出 JSON，不要解释。"},
                            {"role": "user", "content": prompt}], max_tokens=700)
        obj = extract_json_any(raw)
        if isinstance(obj, dict):
            return obj
    except Exception:  # noqa: BLE001
        pass
    return {"found": False}


# ---------- main ----------
def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--limit", type=int, default=0, help="生成条数（0 = 用 --n）")
    ap.add_argument("--n", type=int, default=20000)
    ap.add_argument("--jobs", type=int, default=4)
    ap.add_argument("--seed", type=int, default=42)
    ap.add_argument("--model", default="deepseek-flash")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--only", default="", help="只生成指定意图，逗号分隔，如 review,report")
    ap.add_argument("--out", default=OUT)
    args = ap.parse_args()

    target = args.limit or args.n
    env = Env()
    iso = Isolation()

    from dotenv import load_dotenv  # noqa: PLC0415
    load_dotenv(os.path.join(ROOT, ".env"))
    key = (os.environ.get("DEEPSEEK_API_KEY") or "").strip()
    if not args.dry_run and not key:
        print("缺少 DEEPSEEK_API_KEY（写在 .env 里）", file=sys.stderr)
        return 2

    words = [json.loads(l) for l in open(WORDS, encoding="utf-8") if l.strip()]
    words = [w for w in words if w.get("split") == "train"]   # 训练只用 train 分片
    if not words:
        print("eval/words.jsonl 里没有 split=train 的词", file=sys.stderr)
        return 2

    rng = random.Random(args.seed)
    only = [x.strip() for x in args.only.split(",") if x.strip()] or None
    if only:
        bad = [x for x in only if x not in POOLS]
        if bad:
            print(f"--only 里有未知意图 {bad}", file=sys.stderr)
            return 2
        print(f"只生成：{only}")
    tasks = [build_task(rng, words, env, only) for _ in range(target)]

    # 语料隔离断言
    bad = [(t["text"], iso.check(t["text"])) for t in tasks
           if t.get("text") and iso.check(t["text"])]
    print(f"语料隔离：{len(tasks)} 条任务，冲突 {len(bad)} 条")
    if bad:
        for t, why in bad[:5]:
            print(f"  !! {t} -> {why}", file=sys.stderr)
        return 3

    if args.dry_run:
        for t in tasks[:15]:
            show = t["text"] or f"<生成卡片 {t['word']} / {t.get('level','')}>"
            print(f"  [{t['intent']}] {show}")
        print(f"... 共 {len(tasks)} 条；意图分布 "
              f"{ {k: sum(1 for t in tasks if t['intent'] == k) for k in POOLS} }")
        return 0

    teacher = Teacher(key, args.model)
    t0 = time.time()
    records, fails = [], {}
    lock = threading.Lock()
    done = [0]

    # 边跑边写：20k 条要跑一个多小时，中途断掉不能全丢
    os.makedirs(os.path.dirname(args.out), exist_ok=True)
    out_f = open(args.out, "w", encoding="utf-8")

    def work(task):
        rec, err = run_one(task, teacher, env)
        with lock:
            done[0] += 1
            if rec:
                records.append(rec)
                out_f.write(json.dumps(rec, ensure_ascii=False) + "\n")
                if done[0] % 50 == 0:
                    out_f.flush()
            else:
                k = (err or "").split(":")[0]
                fails[k] = fails.get(k, 0) + 1
            if done[0] % 20 == 0 or done[0] == len(tasks):
                print(f"\r  {done[0]}/{len(tasks)}  ok={len(records)}  fail={sum(fails.values())}",
                      end="", flush=True)

    with ThreadPoolExecutor(max_workers=args.jobs) as ex:
        list(ex.map(work, tasks))
    print()

    # ---- 落盘（已在 work 里逐条写入，这里只关文件）----
    out_f.flush()
    out_f.close()

    # ---- 报账 ----
    peak = is_peak()
    agg = {"hit": 0, "miss": 0, "out": 0, "usd": 0.0}
    for u in teacher.usage:
        p = price_of(u, peak)
        for k in ("hit", "miss", "out"):
            agg[k] += p[k]
        agg["usd"] += p["usd"]

    by_intent = {}
    by_kind = {}
    steps = []
    for r in records:
        by_intent[r["meta"]["intent"]] = by_intent.get(r["meta"]["intent"], 0) + 1
        k = r["meta"].get("kind", "route")
        by_kind[k] = by_kind.get(k, 0) + 1
        steps.append(r["meta"]["n_steps"])

    stats = {
        "target": target, "generated": len(records), "failed": sum(fails.values()),
        "fail_kinds": fails, "api_calls": teacher.calls,
        "tokens": {k: agg[k] for k in ("hit", "miss", "out")},
        "usd": round(agg["usd"], 4), "cny": round(agg["usd"] * USD2CNY, 2),
        "price_band": "peak" if peak else "off-peak",
        "per_traj_usd": round(agg["usd"] / max(1, len(records)), 6),
        "per_traj_cny": round(agg["usd"] * USD2CNY / max(1, len(records)), 4),
        "by_intent": by_intent,
        "by_kind": by_kind,
        "avg_steps": round(sum(steps) / max(1, len(steps)), 2),
        "elapsed_sec": round(time.time() - t0, 1),
        "extrapolated_20k_cny": round(agg["usd"] * USD2CNY / max(1, len(records)) * 20000, 0),
    }
    json.dump(stats, open(STATS, "w", encoding="utf-8"), ensure_ascii=False, indent=2)

    print("\n==== 结果 ====")
    print(f"  生成 {stats['generated']} / 目标 {target}，失败 {stats['failed']} {fails}")
    print(f"  API 调用 {stats['api_calls']} 次，平均每条 {stats['avg_steps']} 步")
    print(f"  token  命中 {agg['hit']:,} / 未命中 {agg['miss']:,} / 输出 {agg['out']:,}")
    print(f"  费用   ${agg['usd']:.4f} ≈ ¥{agg['usd'] * USD2CNY:.2f}（{stats['price_band']}）")
    print(f"  单条   ${stats['per_traj_usd']:.6f} ≈ ¥{stats['per_traj_cny']:.4f}")
    print(f"  外推2万条约 ¥{stats['extrapolated_20k_cny']:.0f}")
    print(f"  用时   {stats['elapsed_sec']}s")
    print(f"  产出   {args.out}")
    print(f"  统计   {STATS}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
