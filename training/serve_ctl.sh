#!/usr/bin/env bash
# training/serve_ctl.sh —— 在租卡上管理评测用的推理服务
#
# 解决三个反复踩的坑：
#   1. serve.py 没传/传了旧版      -> start 前校验文件里有没有 "adapter", default=""
#   2. 前台跑被 Ctrl+C / 断 SSH 带走 -> 一律 nohup + 记 pid
#   3. 起来没起来不知道            -> 轮询 /v1/models，超时自动打日志尾部
#
# 用法：
#   bash training/serve_ctl.sh start                        # 起服务（默认 adapter = outputs/sft-lora）
#   bash training/serve_ctl.sh start /path/to/checkpoint-2644
#   bash training/serve_ctl.sh start --base-only            # 只跑基座（对照组）
#   bash training/serve_ctl.sh status
#   bash training/serve_ctl.sh stop
#   bash training/serve_ctl.sh restart [adapter]
set -uo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
PORT="${PORT:-8000}"
BASE="${BASE:-/root/autodl-tmp/models/Qwen3-4B-Instruct-2507}"
DEFAULT_ADAPTER="$ROOT/training/outputs/sft-lora"
LOG="$ROOT/serve.log"
PIDF="$ROOT/.serve.pid"
SERVE_PY="$ROOT/training/serve.py"

alive() {
  [ -f "$PIDF" ] && kill -0 "$(cat "$PIDF" 2>/dev/null)" 2>/dev/null
}

ready() {
  curl -sf --max-time 3 "http://127.0.0.1:$PORT/v1/models" >/dev/null 2>&1
}

do_stop() {
  if alive; then
    kill "$(cat "$PIDF")" 2>/dev/null || true
    sleep 2
    kill -9 "$(cat "$PIDF")" 2>/dev/null || true
    echo "已停止 (pid $(cat "$PIDF"))"
  else
    # pid 文件丢了也可能是端口被占，兜底按端口找
    local p
    p=$(ss -lptn "sport = :$PORT" 2>/dev/null | grep -oP 'pid=\K[0-9]+' | head -1)
    if [ -n "${p:-}" ]; then kill "$p" 2>/dev/null; echo "已停止占端口的进程 $p"; else echo "没有在跑"; fi
  fi
  rm -f "$PIDF"
}

do_status() {
  if alive && ready; then
    echo "运行中 pid=$(cat "$PIDF") 端口=$PORT"
    printf '模型列表: '
    curl -s --max-time 3 "http://127.0.0.1:$PORT/v1/models"
    echo
  elif alive; then
    echo "进程在 (pid=$(cat "$PIDF")) 但 /v1/models 还没就绪，可能在加载模型"
  else
    echo "未运行"
    return 1
  fi
}

do_start() {
  local adapter="$DEFAULT_ADAPTER"
  case "${1:-}" in
    --base-only) adapter="" ;;
    "") ;;
    *) adapter="$1" ;;
  esac

  if [ ! -f "$SERVE_PY" ]; then
    echo "!! 找不到 $SERVE_PY，先 scp 上传" >&2; return 2
  fi
  # 版本校验：旧版 serve.py 的 --adapter 是必填，不带 adapter 起不来
  if [ -z "$adapter" ] && ! grep -q 'adapter", default=""' "$SERVE_PY"; then
    echo "!! serve.py 是旧版本（--adapter 必填），先 scp 覆盖" >&2; return 2
  fi
  if [ -n "$adapter" ] && [ ! -d "$adapter" ]; then
    echo "!! adapter 目录不存在: $adapter" >&2; return 2
  fi

  do_stop >/dev/null 2>&1 || true

  local args=(--base "$BASE" --port "$PORT")
  [ -n "$adapter" ] && args+=(--adapter "$adapter")

  echo "启动服务：adapter=${adapter:-<基座>}"
  nohup env HF_HUB_OFFLINE=1 python "$SERVE_PY" "${args[@]}" > "$LOG" 2>&1 &
  echo $! > "$PIDF"

  local i
  for i in $(seq 1 60); do
    if ready; then
      echo "就绪（等了 ${i}0 秒）→ http://127.0.0.1:$PORT/v1"
      return 0
    fi
    if ! alive; then
      echo "!! 进程已退出，日志尾部：" >&2; tail -25 "$LOG" >&2; return 1
    fi
    sleep 10
  done
  echo "!! 600 秒仍未就绪，日志尾部：" >&2; tail -25 "$LOG" >&2; return 1
}

case "${1:-status}" in
  start)   shift; do_start "${1:-}" ;;
  stop)    do_stop ;;
  status)  do_status ;;
  restart) shift; do_start "${1:-}" ;;
  *) echo "用法: $0 {start|stop|status|restart} [adapter路径|--base-only]"; exit 2 ;;
esac
