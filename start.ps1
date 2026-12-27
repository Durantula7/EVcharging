<#
.SYNOPSIS
    上海市车桩网充电服务运行监测系统（EVcharging）一键启停脚本。

.DESCRIPTION
    自动清理易冲突的系统环境变量（MYSQL_PASSWORD），按需启动 Docker MySQL（及可选实时栈），
    分别在新窗口拉起 FastAPI 后端（:8000）和 Vue 前端（:5173），等待健康就绪后打开浏览器。

.EXAMPLE
    .\start.ps1
    默认启动：Docker MySQL + FastAPI 后端 + Vue 前端，就绪后打开 /chat。

.EXAMPLE
    .\start.ps1 -CheckDb
    启动并额外执行只读探针（app.agents.hive.probe）校验 18 表与只读权限。

.EXAMPLE
    .\start.ps1 -WithRealtime
    同时启动 Kafka + Flink 实时栈（docker compose --profile realtime）。

.EXAMPLE
    .\start.ps1 -SkipDocker
    跳过 Docker，仅启动前后端（适合本地演示/Mock 模式）。

.EXAMPLE
    .\start.ps1 -Stop
    停止由本脚本拉起的前后端进程（加 -StopDocker 一并停止 Docker 容器，保留数据卷）。
#>

[CmdletBinding()]
param(
    [switch]$SkipDocker,
    [switch]$WithRealtime,
    [switch]$CheckDb,
    [switch]$NoBrowser,
    [ValidateSet("chat", "history", "realtime", "forecast")]
    [string]$Page = "chat",
    [switch]$Stop,
    [switch]$StopDocker
)

$ErrorActionPreference = "Stop"

$RepoRoot = Split-Path -Parent $MyInvocation.MyCommand.Path
$EnvFile = Join-Path $RepoRoot ".env"
$TmpDir = Join-Path $RepoRoot "tmp"
$PidFile = Join-Path $TmpDir "dev-pids.json"
$VenvPython = Join-Path $RepoRoot ".venv\Scripts\python.exe"
$VenvUvicorn = Join-Path $RepoRoot ".venv\Scripts\uvicorn.exe"
$FrontendDir = Join-Path $RepoRoot "frontend"

function Write-Step([string]$Msg) {
    Write-Host ""
    Write-Host "==> $Msg" -ForegroundColor Cyan
}

function Write-Ok([string]$Msg) {
    Write-Host "  [OK] $Msg" -ForegroundColor Green
}

function Write-WarnMsg([string]$Msg) {
    Write-Host "  [WARN] $Msg" -ForegroundColor Yellow
}

function Write-ErrMsg([string]$Msg) {
    Write-Host "  [ERROR] $Msg" -ForegroundColor Red
}

function Read-DotEnvPublic([string]$Path) {
    $result = @{}
    if (-not (Test-Path -LiteralPath $Path)) {
        return $result
    }
    $publicKeys = @(
        "MYSQL_HOST", "MYSQL_PORT", "MYSQL_HOST_PORT", "MYSQL_DATABASE",
        "API_PORT", "VITE_API_BASE_URL", "LLM_ENABLED", "LLM_MODEL"
    )
    foreach ($line in (Get-Content -LiteralPath $Path -Encoding UTF8)) {
        if ($line -match '^\s*([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(.*)\s*$') {
            $k = $matches[1]
            if ($publicKeys -contains $k) {
                $v = $matches[2].Trim()
                if (($v.StartsWith('"') -and $v.EndsWith('"')) -or ($v.StartsWith("'") -and $v.EndsWith("'"))) {
                    $v = $v.Substring(1, $v.Length - 2)
                }
                $result[$k] = $v
            }
        }
    }
    return $result
}

function Test-PortListening([int]$Port) {
    $conn = Get-NetTCPConnection -LocalPort $Port -State Listen -ErrorAction SilentlyContinue
    return [bool]$conn
}

function Stop-ProcessTree([int]$ProcessId) {
    if ($ProcessId -le 0) { return }
    $proc = Get-Process -Id $ProcessId -ErrorAction SilentlyContinue
    if ($null -eq $proc) { return }
    & taskkill.exe /PID $ProcessId /T /F 2>&1 | Out-Null
}

function Wait-HttpReady([string]$Url, [int]$TimeoutSec = 30) {
    $deadline = (Get-Date).AddSeconds($TimeoutSec)
    while ((Get-Date) -lt $deadline) {
        try {
            $resp = Invoke-WebRequest -Uri $Url -UseBasicParsing -TimeoutSec 2 -ErrorAction Stop
            if ($resp.StatusCode -ge 200 -and $resp.StatusCode -lt 500) {
                return $resp
            }
        } catch {
            Start-Sleep -Milliseconds 600
        }
    }
    return $null
}

# --- 停止模式 ---
if ($Stop) {
    Write-Step "停止 EVcharging 开发服务"
    if (Test-Path -LiteralPath $PidFile) {
        try {
            $saved = Get-Content -LiteralPath $PidFile -Raw -Encoding UTF8 | ConvertFrom-Json
            if ($saved.backend_pid) {
                Stop-ProcessTree ([int]$saved.backend_pid)
                Write-Ok "已停止后端进程树 (PID: $($saved.backend_pid))"
            }
            if ($saved.frontend_pid) {
                Stop-ProcessTree ([int]$saved.frontend_pid)
                Write-Ok "已停止前端进程树 (PID: $($saved.frontend_pid))"
            }
        } catch {
            Write-WarnMsg "读取 $PidFile 失败：$($_.Exception.Message)"
        }
        Remove-Item -LiteralPath $PidFile -Force -ErrorAction SilentlyContinue
    } else {
        Write-WarnMsg "未找到 $PidFile（如前后端是手动启动的，请直接关闭对应终端窗口）"
    }

    if ($StopDocker) {
        Write-Step "停止 Docker 容器（保留数据卷）"
        Push-Location $RepoRoot
        try {
            & docker compose --profile realtime stop
            if ($LASTEXITCODE -eq 0) {
                Write-Ok "Docker 容器已停止"
            } else {
                Write-WarnMsg "docker compose stop 返回码：$LASTEXITCODE"
            }
        } finally {
            Pop-Location
        }
    }
    exit 0
}

# --- 清除易导致 1045 覆盖的系统环境变量 ---
if ($env:MYSQL_PASSWORD) {
    Remove-Item Env:MYSQL_PASSWORD -ErrorAction SilentlyContinue
    Write-WarnMsg "检测到系统环境变量 MYSQL_PASSWORD，已在当前启动会话中清除，统一以 .env 为准。"
}

# --- 读取公开配置（绝不读取或回显密码/密钥） ---
$cfg = Read-DotEnvPublic -Path $EnvFile
$MysqlPort = 3306
if ($cfg.ContainsKey("MYSQL_HOST_PORT") -and ($cfg["MYSQL_HOST_PORT"] -match '^\d+$')) {
    $MysqlPort = [int]$cfg["MYSQL_HOST_PORT"]
} elseif ($cfg.ContainsKey("MYSQL_PORT") -and ($cfg["MYSQL_PORT"] -match '^\d+$')) {
    $MysqlPort = [int]$cfg["MYSQL_PORT"]
}

$ApiPort = 8000
if ($cfg.ContainsKey("API_PORT") -and ($cfg["API_PORT"] -match '^\d+$')) {
    $ApiPort = [int]$cfg["API_PORT"]
}
$FrontendPort = 5173

Write-Host "============================================================" -ForegroundColor DarkCyan
Write-Host "  上海市车桩网充电服务运行监测系统 · 一键启动" -ForegroundColor White
Write-Host "  工作目录: $RepoRoot" -ForegroundColor Gray
Write-Host "  MySQL端口: $MysqlPort | 后端: :$ApiPort | 前端: :$FrontendPort" -ForegroundColor Gray
Write-Host "============================================================" -ForegroundColor DarkCyan

# --- 1. 基础文件校验 ---
Write-Step "1/5 检查运行环境"
if (-not (Test-Path -LiteralPath $EnvFile)) {
    Write-ErrMsg "缺少 .env 文件。请先复制 .env.example 为 .env 并填入数据库与模型配置。"
    exit 1
}
if (-not (Test-Path -LiteralPath $VenvUvicorn)) {
    Write-ErrMsg "未找到后端虚拟环境：$VenvUvicorn"
    exit 1
}
if (-not (Test-Path -LiteralPath (Join-Path $FrontendDir "node_modules"))) {
    Write-ErrMsg "前端依赖尚未安装，请先在 frontend 目录运行：npm ci"
    exit 1
}
if ($cfg.ContainsKey("MYSQL_PORT") -and $cfg.ContainsKey("MYSQL_HOST_PORT") -and ($cfg["MYSQL_PORT"] -ne $cfg["MYSQL_HOST_PORT"])) {
    Write-WarnMsg ".env 中 MYSQL_PORT ($($cfg['MYSQL_PORT'])) 与 MYSQL_HOST_PORT ($($cfg['MYSQL_HOST_PORT'])) 不一致，建议保持一致。"
}
# Python 运行依赖预检：缺依赖时后端窗口会直接退出，这里先给出明确修复命令
& $VenvPython -B -c "import fastapi, uvicorn, pymysql, sqlglot, openai, langgraph, confluent_kafka, pyhive, happybase, thrift" 2>$null
if ($LASTEXITCODE -ne 0) {
    Write-ErrMsg "Python 依赖缺失或未安装完整。请先执行：.\.venv\Scripts\python.exe -m pip install -r backend\requirements.txt"
    exit 1
}
Write-Ok "环境与依赖检查通过"

# --- 2. 启动 Docker MySQL（及可选实时栈） ---
if (-not $SkipDocker) {
    Write-Step "2/5 启动 Docker 数据库服务"
    & docker info 2>&1 | Out-Null
    if ($LASTEXITCODE -ne 0) {
        Write-ErrMsg "Docker 引擎未运行，请先打开 Docker Desktop 等待就绪后再重试（或使用 -SkipDocker 仅跑演示模式）。"
        exit 1
    }

    Push-Location $RepoRoot
    try {
        if ($WithRealtime) {
            Write-Host "  正在启动 MySQL + Kafka + Flink (--profile realtime)..." -ForegroundColor Gray
            & docker compose --profile realtime up -d
        } else {
            Write-Host "  正在启动 evcharging-mysql (宿主机端口 $MysqlPort -> 容器 3306)..." -ForegroundColor Gray
            & docker compose up -d mysql
        }
        if ($LASTEXITCODE -ne 0) {
            Write-ErrMsg "docker compose up 失败，请检查上方输出（若端口冲突，请在 .env 中设置 MYSQL_HOST_PORT=3307 和 MYSQL_PORT=3307）。"
            exit 1
        }

        # 核对端口映射确实指向 $MysqlPort（防止沿用旧容器）
        $mappedPort = (& docker port evcharging-mysql 3306 2>&1 | Out-String).Trim()
        if ($mappedPort -notmatch ":$MysqlPort(\s|$)") {
            Write-WarnMsg "检测到 evcharging-mysql 端口映射异常（当前: '$mappedPort'，期望: :$MysqlPort），正在重建容器..."
            & docker compose up -d --force-recreate mysql
            if ($LASTEXITCODE -ne 0) {
                Write-ErrMsg "重建 evcharging-mysql 失败。"
                exit 1
            }
        }

        # 等待 MySQL 容器变为 healthy
        Write-Host "  等待 evcharging-mysql 健康就绪..." -ForegroundColor Gray
        $healthy = $false
        for ($i = 0; $i -lt 45; $i++) {
            $status = (& docker inspect --format "{{if .State.Health}}{{.State.Health.Status}}{{else}}{{.State.Status}}{{end}}" evcharging-mysql 2>$null)
            if ($status -eq "healthy") {
                $healthy = $true
                break
            }
            Start-Sleep -Seconds 2
        }
        if (-not $healthy) {
            Write-ErrMsg "等待 evcharging-mysql 就绪超时，请运行 docker logs --tail 30 evcharging-mysql 排查。"
            exit 1
        }
        Write-Ok "evcharging-mysql 已就绪 (127.0.0.1:$MysqlPort)"

        if ($CheckDb) {
            Write-Host "  正在运行只读探针 (app.agents.hive.probe)..." -ForegroundColor Gray
            if (-not (Test-Path -LiteralPath $TmpDir)) {
                New-Item -ItemType Directory -Path $TmpDir -Force | Out-Null
            }
            Push-Location (Join-Path $RepoRoot "backend")
            try {
                & $VenvPython -m app.agents.hive.probe --json (Join-Path $TmpDir "probe.json")
            } finally {
                Pop-Location
            }
        }
    } finally {
        Pop-Location
    }
} else {
    Write-Step "2/5 跳过 Docker 启动 (-SkipDocker)"
}

# --- 3. 启动 FastAPI 后端 ---
Write-Step "3/5 启动 FastAPI 后端 (:$ApiPort)"
$backendPid = $null
if (Test-PortListening -Port $ApiPort) {
    Write-WarnMsg "端口 $ApiPort 已在监听，跳过重复启动后端。"
} else {
    $backendCmd = @"
`$Host.UI.RawUI.WindowTitle = 'EVcharging Backend (:$ApiPort)'
Remove-Item Env:MYSQL_PASSWORD -ErrorAction SilentlyContinue
Set-Location -LiteralPath '$RepoRoot'
Write-Host 'Starting FastAPI backend on http://127.0.0.1:$ApiPort ...' -ForegroundColor Cyan
& '$VenvUvicorn' app.main:app --app-dir backend --reload --host 127.0.0.1 --port $ApiPort
"@
    $backendProc = Start-Process -FilePath "powershell.exe" `
        -ArgumentList @("-NoExit", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", $backendCmd) `
        -WorkingDirectory $RepoRoot `
        -PassThru
    $backendPid = $backendProc.Id
    Write-Ok "已在新窗口拉起后端 (PID: $backendPid)"
}

# --- 4. 启动 Vue 前端 ---
Write-Step "4/5 启动 Vue 前端 (:$FrontendPort)"
$frontendPid = $null
if (Test-PortListening -Port $FrontendPort) {
    Write-WarnMsg "端口 $FrontendPort 已在监听，跳过重复启动前端。"
} else {
    $frontendCmd = @"
`$Host.UI.RawUI.WindowTitle = 'EVcharging Frontend (:$FrontendPort)'
Set-Location -LiteralPath '$FrontendDir'
Write-Host 'Starting Vite frontend on http://127.0.0.1:$FrontendPort ...' -ForegroundColor Cyan
npm.cmd run dev -- --host 127.0.0.1 --port $FrontendPort
"@
    $frontendProc = Start-Process -FilePath "powershell.exe" `
        -ArgumentList @("-NoExit", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", $frontendCmd) `
        -WorkingDirectory $FrontendDir `
        -PassThru
    $frontendPid = $frontendProc.Id
    Write-Ok "已在新窗口拉起前端 (PID: $frontendPid)"
}

# 保存本次拉起的 PID 以便 -Stop 一键关闭
if ($backendPid -or $frontendPid) {
    if (-not (Test-Path -LiteralPath $TmpDir)) {
        New-Item -ItemType Directory -Path $TmpDir -Force | Out-Null
    }
    $pidRecord = [ordered]@{
        started_at   = (Get-Date -Format "o")
        backend_pid  = $backendPid
        frontend_pid = $frontendPid
    }
    $pidRecord | ConvertTo-Json | Set-Content -LiteralPath $PidFile -Encoding UTF8
}

# --- 5. 等待就绪并打开浏览器 ---
Write-Step "5/5 等待前后端健康就绪"
$healthUrl = "http://127.0.0.1:$ApiPort/api/v1/health"
$healthResp = Wait-HttpReady -Url $healthUrl -TimeoutSec 30
if ($null -ne $healthResp) {
    try {
        $healthJson = $healthResp.Content | ConvertFrom-Json
        $hStatus = $healthJson.data.status
        $mysqlProbe = $healthJson.data.sources | Where-Object { $_.name -eq "mysql" } | Select-Object -First 1
        $mysqlConn = if ($mysqlProbe) { $mysqlProbe.connected } else { "unknown" }
        Write-Ok "后端已就绪：$healthUrl (status=$hStatus, mysql.connected=$mysqlConn)"
    } catch {
        Write-Ok "后端已就绪：$healthUrl"
    }
} else {
    Write-WarnMsg "后端 30 秒内未响应 $healthUrl，请查看后端窗口日志。"
}

$frontendUrl = "http://127.0.0.1:$FrontendPort/$Page"
$feResp = Wait-HttpReady -Url "http://127.0.0.1:$FrontendPort" -TimeoutSec 30
if ($null -ne $feResp) {
    Write-Ok "前端已就绪：http://127.0.0.1:$FrontendPort"
} else {
    Write-WarnMsg "前端 30 秒内未响应，请查看前端窗口日志。"
}

Write-Host ""
Write-Host "============================================================" -ForegroundColor Green
Write-Host "  启动完成！常用访问地址：" -ForegroundColor White
Write-Host "  - 智能问数 : http://127.0.0.1:$FrontendPort/chat" -ForegroundColor Green
Write-Host "  - 历史分析 : http://127.0.0.1:$FrontendPort/history" -ForegroundColor Green
Write-Host "  - 实时监测 : http://127.0.0.1:$FrontendPort/realtime" -ForegroundColor Green
Write-Host "  - 负荷预测 : http://127.0.0.1:$FrontendPort/forecast" -ForegroundColor Green
Write-Host "  - 后端文档 : http://127.0.0.1:$ApiPort/docs" -ForegroundColor Cyan
Write-Host "  - 健康检查 : $healthUrl" -ForegroundColor Cyan
Write-Host "  提示：页面顶栏默认可能是「本地演示」，点一下即可切换到「后端」查真库。" -ForegroundColor Yellow
Write-Host "  停止服务：.\start.ps1 -Stop（加 -StopDocker 一并停容器）" -ForegroundColor Gray
Write-Host "============================================================" -ForegroundColor Green

if (-not $NoBrowser -and ($null -ne $feResp)) {
    Start-Process $frontendUrl
}
