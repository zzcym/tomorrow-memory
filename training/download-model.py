#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
training/download-model.py —— 下载基座模型 Qwen3.5-4B

背景
----
Qwen/Qwen3.5-4B 在 HF 上是 image-text-to-text（多模态），两个 safetensors 合计约 8.7GB
（含视觉塔）。纯文本后训练用不到视觉部分，但加载时要选对类：
    AutoModelForCausalLM            -> 只取语言模型（省显存，推荐先试）
    Qwen3_5VLForConditionalGeneration -> 完整多模态
下载前请确认目标目录所在盘有 ≥10GB 空间。

用法
----
    python training/download-model.py --check                 # 只看体积/文件清单，不下载
    python training/download-model.py                         # 从 HF 下载到 training/models/Qwen3.5-4B
    python training/download-model.py --source mirror         # 走 hf-mirror.com（国内）
    python training/download-model.py --source modelscope     # 走魔搭

依赖：huggingface_hub / modelscope（training/requirements.txt 里都有）
"""
from __future__ import annotations

import argparse
import os
import shutil
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DEFAULT_DIR = os.path.join(ROOT, "training", "models", "Qwen3.5-4B")
# 默认缓存放在仓库同级目录：C:\Users\<user>\.cache 在本机权限异常，且 HF 缓存会有 10GB+
DEFAULT_CACHE = os.path.abspath(os.path.join(ROOT, "..", ".hf_cache"))
REPO_ID = "Qwen/Qwen3.5-4B"


def human(n: float) -> str:
    return f"{n / 1024**3:.2f} GB" if n > 1024**3 else f"{n / 1024**2:.1f} MB"


def free_gb(path: str) -> float:
    p = path
    while p and not os.path.exists(p):
        p = os.path.dirname(p)
    return shutil.disk_usage(p or ".").free / 1024**3


def check() -> int:
    from huggingface_hub import HfApi  # noqa: PLC0415

    api = HfApi()
    info = api.model_info(REPO_ID, files_metadata=True)
    files = [f for f in (info.siblings or [])]
    total = sum((f.size or 0) for f in files)
    print(f"仓库    : {REPO_ID}")
    print(f"类型    : {info.pipeline_tag}  (library={info.library_name})")
    print(f"gated   : {getattr(info, 'gated', None)}")
    print(f"文件    : {len(files)} 个，合计 {human(total)}")
    for f in sorted(files, key=lambda x: -(x.size or 0))[:8]:
        print(f"  {f.rfilename:48} {human(f.size or 0)}")
    need = total / 1024**3 + 2
    print(f"\n需要磁盘 ≥ {need:.1f} GB；当前可用 {free_gb(DEFAULT_DIR):.1f} GB")
    if free_gb(DEFAULT_DIR) < need:
        print("!! 磁盘不够", file=sys.stderr)
        return 1

    # 顺带看看 tokenizer 配置里有没有 tool call 模板（影响对话模板选择）
    try:
        from huggingface_hub import hf_hub_download  # noqa: PLC0415
        cfg = hf_hub_download(REPO_ID, "config.json")
        j = __import__("json").load(open(cfg, encoding="utf-8"))
        for k in ("architectures", "model_type", "num_hidden_layers", "hidden_size",
                  "num_attention_heads", "num_key_value_heads", "torch_dtype", "vision_config"):
            if k in j:
                v = j[k]
                if k == "vision_config" and isinstance(v, dict):
                    v = {kk: v[kk] for kk in list(v)[:4]}
                print(f"config.{k} = {v}")
    except Exception as e:  # noqa: BLE001
        print("（读取 config.json 失败，可忽略）", e)
    return 0


def download(source: str, target: str, revision: str | None = None) -> int:
    os.makedirs(target, exist_ok=True)
    if source == "modelscope":
        from modelscope import snapshot_download  # noqa: PLC0415
        print(f"从 ModelScope 下载 {REPO_ID} -> {target}")
        kw = {"local_dir": target}
        if revision:
            kw["revision"] = revision
        path = snapshot_download(REPO_ID, **kw)
    else:
        if source == "mirror":
            os.environ.setdefault("HF_ENDPOINT", "https://hf-mirror.com")
            print(f"HF 镜像：{os.environ['HF_ENDPOINT']}")
        import inspect  # noqa: PLC0415
        import huggingface_hub  # noqa: PLC0415
        from huggingface_hub import snapshot_download  # noqa: PLC0415

        # 不同版本参数不一致（2.x 已移除 resume_download），按签名自适应
        sig = inspect.signature(snapshot_download).parameters
        kw = {"repo_id": REPO_ID, "local_dir": target}
        if revision:
            kw["revision"] = revision
        if "max_workers" in sig:
            kw["max_workers"] = 4
        if "resume_download" in sig:
            kw["resume_download"] = True
        print(f"从 HuggingFace 下载 {REPO_ID}（hub {huggingface_hub.__version__}）-> {target}")
        path = snapshot_download(**kw)
    total = 0
    for base, _, files in os.walk(path):
        for f in files:
            total += os.path.getsize(os.path.join(base, f))
    print(f"完成：{path}  共 {human(total)}")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--source", choices=["hf", "mirror", "modelscope"], default="hf")
    ap.add_argument("--dir", default=DEFAULT_DIR)
    ap.add_argument("--check", action="store_true", help="只检查体积与配置，不下载")
    ap.add_argument("--cache", default=DEFAULT_CACHE, help="HF/魔搭缓存目录")
    ap.add_argument("--revision", default=None, help="钉住 commit / tag，本地与租卡务必一致")
    args = ap.parse_args()

    # 必须在 import huggingface_hub 之前设置，否则不生效
    os.makedirs(args.cache, exist_ok=True)
    os.environ["HF_HOME"] = args.cache
    os.environ["HF_HUB_CACHE"] = os.path.join(args.cache, "hub")
    os.environ["MODELSCOPE_CACHE"] = os.path.join(args.cache, "modelscope")
    print(f"缓存目录: {args.cache}")

    if args.check:
        return check()
    return download(args.source, args.dir, args.revision)


if __name__ == "__main__":
    raise SystemExit(main())
