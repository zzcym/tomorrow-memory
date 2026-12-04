# training/eval_local.ps1 —— 在本地一键评测远端模型
#
# 前提：另开一个窗口保持 SSH 隧道（把远端 8000 映射到本地）：
#   ssh -p <端口> -L 8000:127.0.0.1:8000 root@connect.westd.seetacloud.com
#
# 用法：
#   .\training\eval_local.ps1 -Label sft-v2-2ep
#   .\training\eval_local.ps1 -Label sft-v2-1ep -Port 8000
#
# 它会：校验隧道 -> 跑 run.mjs -> 把结果改名成 <Label>.jsonl -> 打印全体对照表

param(
  [Parameter(Mandatory = $true)][string]$Label,
  [int]$Port = 8000,
  [string]$SystemFile = "eval/system-sft.txt",
  [string]$Task = "all"
)

$ErrorActionPreference = "Stop"
$root = Split-Path -Parent $PSScriptRoot
Set-Location $root

# 统一 PATH，避免 node/python 找不到（这台机器上有多个 Python）
$machinePath = [Environment]::GetEnvironmentVariable("Path", "Machine")
$userPath = [Environment]::GetEnvironmentVariable("Path", "User")
$env:Path = "$machinePath;$userPath;$env:Path"
$env:PYTHONIOENCODING = "utf-8"

Write-Host "== 1/4 检查隧道 ==" -ForegroundColor Cyan
try {
  $r = Invoke-WebRequest -Uri "http://127.0.0.1:$Port/v1/models" -TimeoutSec 6 -UseBasicParsing
  Write-Host "  服务可达: $($r.Content)" -ForegroundColor Green
} catch {
  Write-Host "  !! 连不上 http://127.0.0.1:$Port" -ForegroundColor Red
  Write-Host "  请另开窗口建隧道：" -ForegroundColor Yellow
  Write-Host "    ssh -p <端口> -L $Port`:127.0.0.1:$Port root@connect.westd.seetacloud.com" -ForegroundColor Yellow
  Write-Host "  并在卡上确认服务已起：" -ForegroundColor Yellow
  Write-Host "    bash training/serve_ctl.sh status" -ForegroundColor Yellow
  exit 1
}

Write-Host "== 2/4 跑评测（约 10-20 分钟）==" -ForegroundColor Cyan
& node "eval/run.mjs" --base-url "http://127.0.0.1:$Port/v1" --model $Label `
  --system-file $SystemFile --task $Task

Write-Host "== 3/4 归档结果 ==" -ForegroundColor Cyan
$latest = Get-ChildItem "eval/results/*.jsonl" | Sort-Object LastWriteTime -Descending | Select-Object -First 1
if (-not $latest) { Write-Host "  !! 没找到结果文件" -ForegroundColor Red; exit 1 }
$dest = "eval/results/$Label.jsonl"
Move-Item $latest.FullName $dest -Force
Write-Host "  -> $dest" -ForegroundColor Green

Write-Host "== 4/4 对照表 ==" -ForegroundColor Cyan
$py = ".\.venv-train\Scripts\python.exe"
if (Test-Path $py) { & $py "training/eval_compare.py" } else { & python "training/eval_compare.py" }
