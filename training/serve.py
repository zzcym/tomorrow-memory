#!/usr/bin/env python -u
# -*- coding: utf-8 -*-
"""
training/serve.py —— 给训练好的 LoRA 起一个 OpenAI 兼容的本地服务

为什么要这个
------------
eval/run.mjs 是走 HTTP 调 OpenAI 兼容接口的。租卡上装 vLLM 有版本风险
（Blackwell / torch 2.8 的组合不一定有轮子），而这里只需要能对话几次、
总共几百个请求，用标准库 http.server 起一个够用，零额外依赖。

加载方式：基座 + LoRA adapter（不合并，省 8GB 磁盘和一次拷贝）

用法
----
    HF_HUB_OFFLINE=1 python training/serve.py \
        --base /root/autodl-tmp/models/Qwen3-4B-Instruct-2507 \
        --adapter /root/autodl-tmp/tomorrow-memory/training/outputs/sft-lora \
        --port 8000

然后在本地（或卡上）跑评测：
    node eval/run.mjs --base-url http://127.0.0.1:8000/v1 --model qwen3-4b-sft
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import torch

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

MODEL = None
TOKENIZER = None
LOCK = threading.Lock()
STATS = {"requests": 0, "prompt_tokens": 0, "output_tokens": 0}


def normalize_messages(messages: list) -> list:
    """把 OpenAI 风格的消息改写成训练时见过的样子。

    训练数据里工具结果是以 user 轮、带「工具返回：」前缀传的，assistant 轮
    只有纯文本（没有 tool_calls 结构）。而 OpenAI 协议用的是 role=tool 和
    tool_calls —— 模型没见过这两种形态，会不知道该怎么继续。
    这里统一改回去，保证训练/推理逐字一致。
    """
    out = []
    for m in messages:
        role = m.get("role")
        content = m.get("content") or ""
        if role == "tool":
            out.append({"role": "user", "content": "工具返回：" + content})
        elif role == "assistant":
            # 丢掉 tool_calls，只保留正文（训练时也是这样）
            out.append({"role": "assistant", "content": content})
        else:
            out.append({"role": role, "content": content})
    return out


def build_prompt(messages: list) -> str:
    """渲染成模型训练时用的那种对话格式"""
    return TOKENIZER.apply_chat_template(
        normalize_messages(messages), tokenize=False, add_generation_prompt=True)


def generate(messages: list, max_new_tokens: int = 512, temperature: float = 0.0) -> tuple[str, int, int]:
    prompt = build_prompt(messages)
    enc = TOKENIZER(prompt, return_tensors="pt").to(MODEL.device)
    n_in = int(enc["input_ids"].shape[1])
    kwargs = dict(
        max_new_tokens=max_new_tokens,
        do_sample=temperature > 0,
        pad_token_id=TOKENIZER.pad_token_id or TOKENIZER.eos_token_id,
    )
    if temperature > 0:
        kwargs["temperature"] = temperature
    with LOCK, torch.no_grad():
        out = MODEL.generate(**enc, **kwargs)
    new_ids = out[0][n_in:]
    text = TOKENIZER.decode(new_ids, skip_special_tokens=True).strip()
    return text, n_in, len(new_ids)


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):  # 静音默认访问日志
        pass

    def _send(self, code: int, obj: dict) -> None:
        body = json.dumps(obj, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):  # noqa: N802
        if self.path.rstrip("/").endswith("/models"):
            self._send(200, {"object": "list", "data": [{"id": "local-sft", "object": "model"}]})
        elif self.path.rstrip("/") in ("", "/health"):
            self._send(200, {"status": "ok", **STATS})
        else:
            self._send(404, {"error": "not found"})

    def do_POST(self):  # noqa: N802
        n = int(self.headers.get("Content-Length") or 0)
        try:
            req = json.loads(self.rfile.read(n) or b"{}")
        except Exception:
            self._send(400, {"error": {"message": "bad json"}})
            return

        messages = req.get("messages") or []
        max_new = min(int(req.get("max_tokens") or 512), 1024)
        temp = float(req.get("temperature") or 0.0)

        t0 = time.time()
        try:
            text, n_in, n_out = generate(messages, max_new, temp)
        except Exception as e:  # noqa: BLE001
            self._send(500, {"error": {"message": f"{type(e).__name__}: {e}"}})
            return

        STATS["requests"] += 1
        STATS["prompt_tokens"] += n_in
        STATS["output_tokens"] += n_out

        self._send(200, {
            "id": f"chatcmpl-{STATS['requests']}",
            "object": "chat.completion",
            "created": int(time.time()),
            "model": req.get("model") or "local-sft",
            "choices": [{
                "index": 0,
                "message": {"role": "assistant", "content": text},
                "finish_reason": "stop",
            }],
            "usage": {
                "prompt_tokens": n_in,
                "completion_tokens": n_out,
                "total_tokens": n_in + n_out,
            },
        })


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--base", required=True, help="基座模型目录")
    ap.add_argument("--adapter", default="", help="LoRA adapter 目录；留空则只跑基座（做对照用）")
    ap.add_argument("--port", type=int, default=8000)
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--max-length", type=int, default=2048)
    args = ap.parse_args()

    global MODEL, TOKENIZER

    from transformers import AutoModelForCausalLM, AutoTokenizer  # noqa: PLC0415

    print("加载 tokenizer...")
    TOKENIZER = AutoTokenizer.from_pretrained(args.base)
    if TOKENIZER.pad_token is None:
        TOKENIZER.pad_token = TOKENIZER.eos_token

    print("加载基座（bf16）...")
    MODEL = AutoModelForCausalLM.from_pretrained(
        args.base, torch_dtype=torch.bfloat16, device_map={"": 0},
        use_kernels=False,
    )

    if args.adapter:
        print(f"加载 LoRA adapter: {args.adapter}")
        from peft import PeftModel  # noqa: PLC0415
        MODEL = PeftModel.from_pretrained(MODEL, args.adapter)
    else:
        print("未指定 adapter：只跑基座（对照组）")
    MODEL.eval()
    MODEL.config.use_cache = True

    print(f"显存 {torch.cuda.memory_allocated()/1024**3:.2f} GB")
    srv = ThreadingHTTPServer((args.host, args.port), Handler)
    print(f"服务已启动: http://{args.host}:{args.port}/v1  (Ctrl+C 停止)")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\n停止。统计:", STATS)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
