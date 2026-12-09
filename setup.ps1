# 一键安装（Windows PowerShell）
#   powershell -ExecutionPolicy Bypass -File .\setup.ps1
#   powershell -ExecutionPolicy Bypass -File .\setup.ps1 -CpuOnly
#   powershell -ExecutionPolicy Bypass -File .\setup.ps1 -PythonExe "C:\Python312\python.exe"
param(
    [switch]$CpuOnly,
    [string]$PythonExe = "python",
    [string]$IndexUrl = "https://pypi.tuna.tsinghua.edu.cn/simple"
)

$ErrorActionPreference = "Stop"
Set-Location $PSScriptRoot

function Invoke-Pip {
    param([string[]]$Arguments)
    & $py -m pip @Arguments
    if ($LASTEXITCODE -ne 0) {
        Write-Host ""
        Write-Host "安装失败：pip $($Arguments -join ' ')" -ForegroundColor Red
        exit 1
    }
}

# ---------- 0. 解释器版本闸门（最容易踩的坑）----------
# rapidocr-onnxruntime 1.4.4 只发布到 3.12 的轮子，onnxruntime 1.22 也没有 3.13/3.14 版本。
# 系统 PATH 上的 python 常常是 3.13+，直接装必然失败，所以先拦下来。
$verInfo = & $PythonExe -c "import sys; print('%d.%d' % sys.version_info[:2])" 2>$null
if ($LASTEXITCODE -ne 0) {
    Write-Host "找不到可用的 Python：$PythonExe" -ForegroundColor Red
    exit 1
}
$major = [int]($verInfo.Split('.')[0])
$minor = [int]($verInfo.Split('.')[1])
Write-Host "检测到 Python $verInfo"
if ($major -ne 3 -or $minor -lt 11 -or $minor -ge 13) {
    Write-Host ""
    Write-Host "本项目需要 Python 3.11 / 3.12（推荐 3.12），当前是 $verInfo。" -ForegroundColor Red
    Write-Host "原因：rapidocr-onnxruntime 1.4.4 只发布到 3.12 的轮子，onnxruntime 1.22 也没有 3.13/3.14 版本。" -ForegroundColor Yellow
    Write-Host "做法：装一个 Python 3.12，然后用 -PythonExe 指过去：" -ForegroundColor Yellow
    Write-Host '  powershell -ExecutionPolicy Bypass -File .\setup.ps1 -PythonExe "C:\Python312\python.exe"' -ForegroundColor Yellow
    exit 1
}

Write-Host "=== 1/4 创建虚拟环境 ===" -ForegroundColor Cyan
if (-not (Test-Path ".venv\Scripts\python.exe")) {
    & $PythonExe -m venv .venv
    if ($LASTEXITCODE -ne 0) { Write-Host "创建 venv 失败" -ForegroundColor Red; exit 1 }
}
$py = ".\.venv\Scripts\python.exe"

Write-Host "=== 2/4 安装基础依赖 ===" -ForegroundColor Cyan
Invoke-Pip @("install", "-q", "--upgrade", "pip", "-i", $IndexUrl)
Invoke-Pip @("install", "-q", "-r", "requirements.txt", "-i", $IndexUrl)

Write-Host "=== 3/4 安装 OCR 运行时（顺序很关键）===" -ForegroundColor Cyan
# rapidocr 默认会拉 plain onnxruntime，和 onnxruntime-gpu 写进同一个目录互相覆盖，必须 --no-deps
Invoke-Pip @("install", "-q", "--force-reinstall", "--no-deps", "rapidocr-onnxruntime==1.4.4", "-i", $IndexUrl)
if ($CpuOnly) {
    Write-Host "  -> 纯 CPU 模式" -ForegroundColor Yellow
    Invoke-Pip @("install", "-q", "onnxruntime==1.22.0", "-i", $IndexUrl)
    # 卸载时 pip 会往 stderr 写 "Skipping ... not installed"，PowerShell 会当成错误刷屏，这里吞掉
    $null = & $py -m pip uninstall -q -y onnxruntime-gpu 2>&1
} else {
    Write-Host "  -> GPU 模式（需要 CUDA 12 + cuDNN 9；没有就加 -CpuOnly 重跑）" -ForegroundColor Yellow
    Invoke-Pip @("install", "-q", "onnxruntime-gpu==1.22.0", "-i", $IndexUrl)
    $null = & $py -m pip uninstall -q -y onnxruntime 2>&1
}

Write-Host "=== 4/4 自检 ===" -ForegroundColor Cyan
& $py -c @"
import onnxruntime as ort
print('onnxruntime', ort.__version__)
print('providers  ', ort.get_available_providers())
if 'CUDAExecutionProvider' not in ort.get_available_providers():
    print('')
    print('[提示] 当前没有可用 CUDA，会走 CPU（约 0.3-1.5 秒/帧）。')
    print('       要用 GPU：装 CUDA 12 + cuDNN 9，把含 cudnn*.dll 的目录设进环境变量')
    print('       LIVECHAT_CUDA_DLL_DIR 后重跑本脚本。')
"@

Write-Host ""
Write-Host "安装完成。接下来：" -ForegroundColor Green
Write-Host "  1) 打开抖音 PC 客户端，进一个直播间，窗口最大化"
Write-Host "  2) .\livechat.cmd find-window          # 自检能否读到评论区"
Write-Host "  3) .\livechat.cmd watch --auto --room 主播名"
