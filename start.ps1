<#
.SYNOPSIS
    上海市车桩网充电服务运行监测系统（EVcharging）一键启停脚本。

.DESCRIPTION
    自动清理易冲突的系统环境变量（MYSQL_PASSWORD），默认启动完整链路：
    Docker MySQL + Kafka + Flink 实时栈（--profile realtime）、Flink SQL 作业、实时消费者、
    契约真实 1x 回放生成器、FastAPI 后端（:8000）和 Vue 前端（:5173，默认后台运行，日志写入 tmp/api.*.log、tmp/web.*.log）；前后端就绪后先打开浏览器，
    再完成实时链路重置与启动（实时页会先显示等待窗口，首窗约 2 分钟后自动出现：启动流程约 45-50 秒
    + 生成器加载约 15 秒 + 首个 partial 需约 60 秒）。

.EXAMPLE
    .\start.ps1
    默认真实链路：Docker MySQL + Kafka/Flink + 后端/前端 + 实时消费者 + 真实 1x 回放生成器。
    新一轮开始前自动重置：取消旧 Flink 作业、清空 checkpoint、删除消费组、清空 MySQL rt_* 表
    （rt_rule_config 默认保留大屏调整过的 p1 阈值/开关，-ResetRealtimeRules 才恢复种子默认）。
    默认提交 window.sql，从 2026-09-07 00:00 起回放 slots 1-96（每 10 秒一批、每 15 分钟 90 个节拍，
    全天约 24 小时，可用 -RealtimeSlots 收窄），并打开 /realtime?source=backend。
    首次打开实时页有约 2 分钟等待期（启动约 45-50 秒 + CSV 加载约 15 秒 + partial 需水位线越过 30 秒约 60 秒）；需要立即看到推进请用下面的快速演示。

.EXAMPLE
    .\start.ps1 -NoRealtime
    不启动 Kafka/Flink/消费者/生成器，只起 Docker MySQL + FastAPI 后端 + Vue 前端；
    适合只调试智能问数/历史/预测，或运行后端测试时使用（等价于旧版无参数行为）。

.EXAMPLE
    .\start.ps1 -RealtimeSlotSeconds 10
    快速演示档（演示扩展，不替代任务书 10 秒/90 节拍契约）：提交 window-compressed.sql，
    每 15 分钟业务时段=10 秒墙钟（×90），6 个事件节拍/时段，全天约 16 分钟；启动链路约 45 秒 + 生成器加载约 15 秒，约 1 分钟后开始出窗口。
    -RealtimeSlots / -RealtimeOnly / -RealtimeGroup / -ResumeReplay 可调整范围与数据侧；
    -WithRealtime 仍兼容接受（默认已启用实时链路）。

.EXAMPLE
    .\start.ps1 -CheckDb
    启动并额外执行只读探针（app.agents.hive.probe）校验 18 表与只读权限。

.EXAMPLE
    .\start.ps1 -SkipDocker
    跳过 Docker，仅启动前后端（适合本地演示/Mock 模式；除非同时显式加 -WithRealtime，否则不启动实时链路）。

.EXAMPLE
    .\start.ps1 -Stop
    停止本项目的前后端进程（按 PID 记录、进程命令行与端口清理，含非本脚本启动的 uvicorn/vite 开发进程）、
    实时消费者、回放生成器进程；加 -StopDocker 一并停止全部 Docker Compose 服务容器（保留数据卷）。
#>

[CmdletBinding()]
param(
    [switch]$SkipDocker,
    [switch]$WithRealtime,
    [switch]$NoRealtime,
    [string]$RealtimeSlots = "1-96",
    [double]$RealtimeSlotSeconds = 0,
    [switch]$ResumeReplay,
    [switch]$ResetRealtimeRules,
    [string]$RealtimeOnly = "vehicle,power,pile",
    [string]$RealtimeGroup = "cpw-live",
    [switch]$CheckDb,
    [switch]$NoBrowser,
    [ValidateSet("chat", "history", "realtime", "forecast")]
    [string]$Page = "realtime",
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
        "API_PORT", "VITE_API_BASE_URL", "LLM_ENABLED", "LLM_MODEL", "LLM_BASE_URL"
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

function Invoke-NativeText([string]$FilePath, [string[]]$Arguments) {
    # Windows PowerShell 5.1 turns native stderr into NativeCommandError when redirected and
    # $ErrorActionPreference='Stop'; Docker/Java emit harmless warnings on stderr, so capture
    # both streams with Continue and report the real process exit code instead.
    $prev = $ErrorActionPreference
    $ErrorActionPreference = 'Continue'
    try {
        $out = (& $FilePath @Arguments 2>&1 | Out-String)
        return [pscustomobject]@{ Output = $out; ExitCode = $LASTEXITCODE }
    } finally {
        $ErrorActionPreference = $prev
    }
}

function Invoke-NativeToFile([string]$FilePath, [string[]]$Arguments, [string]$LogFile) {
    $prev = $ErrorActionPreference
    $ErrorActionPreference = 'Continue'
    try {
        & $FilePath @Arguments *> $LogFile
        return $LASTEXITCODE
    } finally {
        $ErrorActionPreference = $prev
    }
}

function Stop-ProcessTree([int]$ProcessId) {
    if ($ProcessId -le 0) { return }
    $proc = Get-Process -Id $ProcessId -ErrorAction SilentlyContinue
    if ($null -eq $proc) { return }
    [void](Invoke-NativeText -FilePath "taskkill.exe" -Arguments @("/PID", "$ProcessId", "/T", "/F"))
}

function Stop-RealtimeConsumerGracefully([string]$StopFile, [int]$TimeoutSec = 6) {
    if (-not (Test-Path -LiteralPath $TmpDir)) {
        New-Item -ItemType Directory -Path $TmpDir -Force | Out-Null
    }
    New-Item -ItemType File -Path $StopFile -Force | Out-Null
    try {
        $deadline = (Get-Date).AddSeconds($TimeoutSec)
        while ((Get-Date) -lt $deadline) {
            Start-Sleep -Milliseconds 500
            $left = @(Get-CimInstance Win32_Process -Filter "Name='python.exe'" -ErrorAction SilentlyContinue |
                Where-Object { $_.CommandLine -match 'consume_window_agg\.py' })
            if ($left.Count -eq 0) { return $true }
        }
        return $false
    } finally {
        Remove-Item -LiteralPath $StopFile -Force -ErrorAction SilentlyContinue
    }
}

function Stop-RealtimeProcesses {
    $stopped = 0
    $targets = @(Get-CimInstance Win32_Process -ErrorAction SilentlyContinue | Where-Object {
        $_.ProcessId -ne $PID -and $_.CommandLine -and
        ($_.Name -eq 'python.exe' -or $_.Name -eq 'powershell.exe') -and
        ($_.CommandLine -match 'gen_10s_stream\.py' -or $_.CommandLine -match 'consume_window_agg\.py')
    })
    foreach ($t in $targets) {
        if (Get-Process -Id $t.ProcessId -ErrorAction SilentlyContinue) {
            Stop-ProcessTree ([int]$t.ProcessId)
            $stopped++
        }
    }
    return $stopped
}

function Get-ProjectDevProcessIds {
    $rootPattern = [regex]::Escape($RepoRoot)
    $seen = New-Object 'System.Collections.Generic.HashSet[int]'
    $targets = @()
    foreach ($proc in @(Get-CimInstance Win32_Process -ErrorAction SilentlyContinue)) {
        if ($proc.ProcessId -eq $PID -or -not $proc.CommandLine) { continue }
        $name = [string]$proc.Name
        $cmd = [string]$proc.CommandLine
        $isTarget = $false
        # Hidden wrapper windows spawned by start.ps1 (backend/frontend).
        if ($name -match '^(powershell|pwsh)\.exe$' -and
            $cmd -match 'EVcharging (Backend|Frontend)' -and $cmd -match $rootPattern) {
            $isTarget = $true
        }
        # Backend reloader parent and worker (uvicorn app.main:app).
        elseif ($name -match '^pythonw?\.exe$' -and
            $cmd -match '(?i)(uvicorn|app\.main:app)' -and $cmd -match $rootPattern) {
            $isTarget = $true
        }
        # Frontend Vite node process and its cmd shim.
        elseif ($name -match '^node\.exe$' -and $cmd -match '(?i)vite' -and $cmd -match $rootPattern) {
            $isTarget = $true
        }
        elseif ($name -match '^cmd\.exe$' -and $cmd -match '(?i)vite' -and
                $cmd -match "(?i)--port\s+$FrontendPort\b") {
            $isTarget = $true
        }
        if ($isTarget -and $seen.Add([int]$proc.ProcessId)) {
            $targets += [int]$proc.ProcessId
        }
    }
    # Port fallback for manually started dev servers whose command line omitted the repo path.
    foreach ($port in @($ApiPort, $FrontendPort)) {
        foreach ($conn in @(Get-NetTCPConnection -LocalPort $port -State Listen -ErrorAction SilentlyContinue)) {
            $owner = [int]$conn.OwningProcess
            if ($owner -le 0 -or $owner -eq $PID -or -not $seen.Add($owner)) { continue }
            $proc = Get-CimInstance Win32_Process -Filter "ProcessId=$owner" -ErrorAction SilentlyContinue
            if ($null -eq $proc -or -not $proc.CommandLine) { continue }
            $cmd = [string]$proc.CommandLine
            $matchesPort = if ($port -eq $ApiPort) {
                $cmd -match '(?i)(uvicorn|app\.main:app)'
            } else {
                $cmd -match '(?i)vite'
            }
            if ($matchesPort) { $targets += $owner }
        }
    }
    return $targets
}

function Stop-ProjectDevProcesses {
    $stopped = 0
    foreach ($procId in @(Get-ProjectDevProcessIds)) {
        $proc = Get-Process -Id $procId -ErrorAction SilentlyContinue
        if ($null -eq $proc) { continue }
        Stop-ProcessTree $procId
        Write-Ok "已停止项目开发进程 (PID: $procId, $($proc.ProcessName))"
        $stopped++
    }
    return $stopped
}

function Get-FlinkWindowJobs {
    try {
        $overview = Invoke-RestMethod -Uri "http://localhost:8081/jobs/overview" -TimeoutSec 5
        return @($overview.jobs | Where-Object { $_.name -match 'cpw_window' })
    } catch {
        return @()
    }
}

function Get-FlinkActiveWindowJobs {
    return @(Get-FlinkWindowJobs | Where-Object {
        $_.state -in @("RUNNING", "RESTARTING", "CREATED", "RECONCILING", "INITIALIZING")
    })
}

function Cancel-FlinkWindowJobs {
    $jobs = @(Get-FlinkActiveWindowJobs)
    foreach ($job in $jobs) {
        [void](Invoke-NativeText -FilePath "curl.exe" -Arguments @("-s", "-X", "PATCH", "http://localhost:8081/jobs/$($job.jid)?mode=cancel"))
    }
    $deadline = (Get-Date).AddSeconds(25)
    while ((Get-Date) -lt $deadline) {
        if (@(Get-FlinkActiveWindowJobs).Count -eq 0) { return $jobs.Count }
        Start-Sleep -Milliseconds 800
    }
    return $jobs.Count
}

function Clear-FlinkCheckpoints {
    $cpDir = Join-Path $TmpDir "flink-checkpoints"
    if (Test-Path -LiteralPath $cpDir) {
        Get-ChildItem -LiteralPath $cpDir -Force -ErrorAction SilentlyContinue |
            Remove-Item -Recurse -Force -ErrorAction SilentlyContinue
    }
}

function Remove-KafkaGroup([string]$Group) {
    Push-Location $RepoRoot
    try {
        for ($i = 0; $i -lt 15; $i++) {
            $res = Invoke-NativeText -FilePath "docker" -Arguments @(
                "compose", "exec", "-T", "broker", "/opt/kafka/bin/kafka-consumer-groups.sh",
                "--bootstrap-server", "broker:19092", "--delete", "--group", $Group
            )
            if ($res.ExitCode -eq 0) { return $true }
            if ($res.Output -match 'does not exist|not found') { return $true }
            Start-Sleep -Seconds 1
        }
        return $false
    } finally {
        Pop-Location
    }
}

function Wait-KafkaConsumerReady([string]$Group, [int]$TimeoutSec = 20) {
    Push-Location $RepoRoot
    try {
        $deadline = (Get-Date).AddSeconds($TimeoutSec)
        while ((Get-Date) -lt $deadline) {
            $res = Invoke-NativeText -FilePath "docker" -Arguments @(
                "compose", "exec", "-T", "broker", "/opt/kafka/bin/kafka-consumer-groups.sh",
                "--bootstrap-server", "broker:19092", "--describe", "--group", $Group
            )
            # Kafka may still report stored offsets from the previous consumer.
            # Verify all topics have an active assignment on the same consumer.
            if ($res.ExitCode -eq 0) {
                $assignments = [regex]::Matches($res.Output, '(?m)^\s*\S+\s+(cpw-window-agg|cpw-heartbeat|cpw-pile|cpw-window-partial)\s+(\d+)\s+\S+\s+\S+\s+\S+\s+((?:rdkafka|consumer-)\S*)')
                $members = @($assignments | ForEach-Object { $_.Groups[3].Value } | Select-Object -Unique)
                $aggregates = @($assignments | Where-Object { $_.Groups[1].Value -eq 'cpw-window-agg' })
                $topics = @($assignments | ForEach-Object { $_.Groups[1].Value } | Select-Object -Unique)
                if ($members.Count -eq 1 -and $aggregates.Count -eq 6 -and $topics.Count -eq 4) { return $true }
            }
            Start-Sleep -Milliseconds 700
        }
        return $false
    } finally {
        Pop-Location
    }
}

function Submit-FlinkWindowSql([string]$SqlPath) {
    if (-not (Test-Path -LiteralPath $TmpDir)) {
        New-Item -ItemType Directory -Path $TmpDir -Force | Out-Null
    }
    Push-Location $RepoRoot
    try {
        [void](Invoke-NativeToFile -FilePath "docker" -Arguments @(
            "compose", "exec", "-T", "jobmanager", "/opt/flink/bin/sql-client.sh", "-f", $SqlPath
        ) -LogFile (Join-Path $TmpDir "flink-submit.log"))
    } finally {
        Pop-Location
    }
    for ($i = 0; $i -lt 30; $i++) {
        Start-Sleep -Seconds 2
        if (@(Get-FlinkActiveWindowJobs | Where-Object { $_.state -eq "RUNNING" }).Count -gt 0) { return $true }
    }
    return $false
}

function Wait-HttpReady([string]$Url, [int]$TimeoutSec = 30) {
    $deadline = (Get-Date).AddSeconds($TimeoutSec)
    while ((Get-Date) -lt $deadline) {
        try {
            $resp = Invoke-WebRequest -Uri $Url -UseBasicParsing -TimeoutSec 12 -ErrorAction Stop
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
    $stopCfg = Read-DotEnvPublic -Path $EnvFile
    $ApiPort = 8000
    if ($stopCfg.ContainsKey("API_PORT") -and $stopCfg["API_PORT"] -match '^\d+$') {
        $ApiPort = [int]$stopCfg["API_PORT"]
    }
    $FrontendPort = 5173
    [void](Stop-RealtimeConsumerGracefully -StopFile (Join-Path $TmpDir "realtime_consumer.stop") -TimeoutSec 4)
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
            if ($saved.consumer_pid) {
                Stop-ProcessTree ([int]$saved.consumer_pid)
                Write-Ok "已停止实时消费者进程树 (PID: $($saved.consumer_pid))"
            }
            if ($saved.generator_pid) {
                Stop-ProcessTree ([int]$saved.generator_pid)
                Write-Ok "已停止实时回放生成器进程树 (PID: $($saved.generator_pid))"
            }
        } catch {
            Write-WarnMsg "读取 $PidFile 失败：$($_.Exception.Message)"
        }
        Remove-Item -LiteralPath $PidFile -Force -ErrorAction SilentlyContinue
    } else {
        Write-WarnMsg "未找到 $PidFile，将按项目进程命令行与端口清理前后端。"
    }
    $orphanRealtime = Stop-RealtimeProcesses
    if ($orphanRealtime -gt 0) {
        Write-Ok "已清理额外实时生成器/消费者进程 ($orphanRealtime 个)"
    }
    [void](Stop-ProjectDevProcesses)

    if ($StopDocker) {
        Write-Step "停止全部 Docker Compose 容器（保留数据卷）"
        Push-Location $RepoRoot
        try {
            & docker compose --profile all stop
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
$depProbe = Invoke-NativeText -FilePath $VenvPython -Arguments @(
    "-B", "-c", "import fastapi, uvicorn, pymysql, sqlglot, openai, confluent_kafka, pyhive, happybase, thrift"
)
if ($depProbe.ExitCode -ne 0) {
    Write-ErrMsg "Python 依赖缺失或未安装完整。请先执行：.\.venv\Scripts\python.exe -m pip install -r backend\requirements.txt"
    exit 1
}
Write-Ok "环境与依赖检查通过"

# 默认启用完整实时链路（方案 A）；-NoRealtime 关闭；-SkipDocker 默认隐含关闭实时链路，
# 除非显式同时给出 -WithRealtime（兼容旧用法：连接已有 Flink）。
$explicitWithRealtime = $PSBoundParameters.ContainsKey("WithRealtime")
if ($NoRealtime -and $explicitWithRealtime) {
    Write-WarnMsg "-WithRealtime 与 -NoRealtime 同时指定：按 -NoRealtime 处理（仅启动前后端）。"
}
$useRealtime = -not $NoRealtime
if ($SkipDocker -and -not $explicitWithRealtime) {
    $useRealtime = $false
}

if ($useRealtime -and $RealtimeSlotSeconds -lt 0) {
    Write-ErrMsg "-RealtimeSlotSeconds 不能为负数（0=真实 1x 节拍；>0=压缩回放每时段墙钟秒数，如 10）"
    exit 1
}
if ($useRealtime -and -not $ResumeReplay) {
    # Stop the old replay processes before docker compose up: if compose recreates the Flink
    # containers (new mounts/env), old readers would otherwise error against a half-restarted stack.
    [void](Stop-RealtimeConsumerGracefully -StopFile (Join-Path $TmpDir "realtime_consumer.stop") -TimeoutSec 5)
    $oldRealtime = Stop-RealtimeProcesses
    if ($oldRealtime -gt 0) {
        Write-Ok "已停止旧实时回放生成器/消费者 ($oldRealtime 个进程)"
    }
}

# --- 2. 启动 Docker MySQL（及可选实时栈） ---
if (-not $SkipDocker) {
    Write-Step "2/5 启动 Docker 数据库服务"
    if (-not (Get-Command docker -ErrorAction SilentlyContinue)) {
        Write-ErrMsg "未找到 Docker CLI，请先安装并打开 Docker Desktop 后再重试（或使用 -SkipDocker 仅跑演示模式）。"
        exit 1
    }
    $dockerInfo = Invoke-NativeText -FilePath "docker" -Arguments @("info", "--format", "{{.ServerVersion}}")
    if ($dockerInfo.ExitCode -ne 0) {
        $desktop = Join-Path $env:ProgramFiles 'Docker\Docker\Docker Desktop.exe'
        if (Test-Path -LiteralPath $desktop) {
            Write-Host "  正在启动 Docker Desktop，等待引擎就绪..." -ForegroundColor Gray
            Start-Process -FilePath $desktop -ArgumentList '--minimized' -WindowStyle Hidden
            for ($i = 0; $i -lt 45; $i++) {
                Start-Sleep -Seconds 2
                $dockerInfo = Invoke-NativeText -FilePath "docker" -Arguments @("info", "--format", "{{.ServerVersion}}")
                if ($dockerInfo.ExitCode -eq 0) { break }
            }
        }
    }
    if ($dockerInfo.ExitCode -ne 0) {
        Write-ErrMsg "Docker 引擎未运行，请先打开 Docker Desktop 等待就绪后再重试（或使用 -SkipDocker 仅跑演示模式）。"
        exit 1
    }

    Push-Location $RepoRoot
    try {
        if ($useRealtime) {
            # Checkpoint storage is a shared host bind mount (Flink container runs as user flink).
            New-Item -ItemType Directory -Path (Join-Path $TmpDir "flink-checkpoints") -Force | Out-Null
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
        $portInfo = Invoke-NativeText -FilePath "docker" -Arguments @("port", "evcharging-mysql", "3306")
        $mappedPort = $portInfo.Output.Trim()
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
            $inspect = Invoke-NativeText -FilePath "docker" -Arguments @(
                "inspect", "--format", "{{if .State.Health}}{{.State.Health.Status}}{{else}}{{.State.Status}}{{end}}", "evcharging-mysql"
            )
            $status = $inspect.Output.Trim()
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

        Write-Host "  正在检查随仓库提供的 P4 预测结果，首次导入需要一些时间..." -ForegroundColor Gray
        $importRes = Invoke-NativeText -FilePath $VenvPython -Arguments @(
            "-B", (Join-Path $RepoRoot "scripts\forecast\import_bundle.py")
        )
        if ($importRes.ExitCode -ne 0) {
            throw ("预测结果导入失败，请检查数据库连接与 backend/requirements.txt：" + $importRes.Output.Trim())
        }
        if ($importRes.Output.Trim()) {
            Write-Host ("  " + $importRes.Output.Trim()) -ForegroundColor DarkGray
        }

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

# Only start local inference for the explicit loopback configuration.
if ($cfg["LLM_ENABLED"] -eq "true" -and $cfg["LLM_BASE_URL"] -eq "http://127.0.0.1:11434/v1") {
    if (-not (Test-PortListening -Port 11434)) {
        $ollama = Get-Command ollama.exe -ErrorAction SilentlyContinue
        if ($ollama) {
            $env:OLLAMA_HOST = "127.0.0.1:11434"
            Start-Process -FilePath $ollama.Source -ArgumentList "serve" -WindowStyle Hidden
            for ($i = 0; $i -lt 15; $i++) {
                if (Test-PortListening -Port 11434) { break }
                Start-Sleep -Seconds 1
            }
        }
    }
    if (Test-PortListening -Port 11434) {
        Write-Ok ("本机 Ollama 已启动，配置模型 " + $cfg["LLM_MODEL"])
    } else {
        Write-WarnMsg "Ollama 暂未就绪，问数可使用规则模板。"
    }
}

# --- 3. 启动 FastAPI 后端 ---
Write-Step "3/5 启动 FastAPI 后端 (:$ApiPort)"
$backendPid = $null
if (Test-PortListening -Port $ApiPort) {
    Write-WarnMsg "端口 $ApiPort 已在监听，跳过重复启动后端。"
} else {
    New-Item -ItemType Directory -Path $TmpDir -Force | Out-Null
    $backendCmd = @"
`$Host.UI.RawUI.WindowTitle = 'EVcharging Backend (:$ApiPort)'
Remove-Item Env:MYSQL_PASSWORD -ErrorAction SilentlyContinue
Set-Location -LiteralPath '$RepoRoot'
Write-Host 'Starting FastAPI backend on http://127.0.0.1:$ApiPort ...' -ForegroundColor Cyan
& '$VenvUvicorn' app.main:app --app-dir backend --reload --reload-dir backend --host 127.0.0.1 --port $ApiPort
"@
    $backendProc = Start-Process -FilePath "powershell.exe" `
        -ArgumentList @("-NoExit", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", $backendCmd) `
        -WorkingDirectory $RepoRoot -WindowStyle Hidden `
        -RedirectStandardOutput (Join-Path $TmpDir "api.out.log") -RedirectStandardError (Join-Path $TmpDir "api.err.log") `
        -PassThru
    $backendPid = $backendProc.Id
    Write-Ok "已在后台拉起后端 (PID: $backendPid, 日志 tmp/api.*.log)"
}

# --- 4. 启动 Vue 前端 ---
Write-Step "4/5 启动 Vue 前端 (:$FrontendPort)"
$frontendPid = $null
if (Test-PortListening -Port $FrontendPort) {
    Write-WarnMsg "端口 $FrontendPort 已在监听，跳过重复启动前端。"
} else {
    New-Item -ItemType Directory -Path $TmpDir -Force | Out-Null
    $frontendCmd = @"
`$Host.UI.RawUI.WindowTitle = 'EVcharging Frontend (:$FrontendPort)'
Set-Location -LiteralPath '$FrontendDir'
Write-Host 'Starting Vite frontend on http://127.0.0.1:$FrontendPort ...' -ForegroundColor Cyan
npm.cmd run dev -- --host 127.0.0.1 --port $FrontendPort
"@
    $frontendProc = Start-Process -FilePath "powershell.exe" `
        -ArgumentList @("-NoExit", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", $frontendCmd) `
        -WorkingDirectory $FrontendDir -WindowStyle Hidden `
        -RedirectStandardOutput (Join-Path $TmpDir "web.out.log") -RedirectStandardError (Join-Path $TmpDir "web.err.log") `
        -PassThru
    $frontendPid = $frontendProc.Id
    Write-Ok "已在后台拉起前端 (PID: $frontendPid, 日志 tmp/web.*.log)"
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
    Write-WarnMsg "后端 30 秒内未响应 $healthUrl，请查看 tmp/api.err.log。"
}

$frontendUrl = "http://127.0.0.1:$FrontendPort/$Page"
$wantBackendSource = ($useRealtime -and $Page -eq "realtime") -or (
    -not $SkipDocker -and $Page -in @("chat", "history", "realtime") -and $mysqlConn -eq $true
)
if ($wantBackendSource) {
    # Frontend dev defaults to Mock; explicit source=backend opens real DB / live chain.
    $frontendUrl += "?source=backend"
}
$feResp = Wait-HttpReady -Url "http://127.0.0.1:$FrontendPort" -TimeoutSec 30
if ($null -ne $feResp) {
    Write-Ok "前端已就绪：http://127.0.0.1:$FrontendPort"
} else {
    Write-WarnMsg "前端 30 秒内未响应，请查看 tmp/web.err.log。"
}

# --- 先打开浏览器；实时链路尚未完成时页面会自动轮询，首窗出现后自动显示 ---
if (-not $NoBrowser -and ($null -ne $feResp)) {
    Start-Process $frontendUrl
}

# --- 实时链路（在前后端启动后执行，避免 Flink 提交阻塞页面打开） ---
# --- 2.5 实时链路（默认启用；-NoRealtime 关闭）：重置 + 提交 Flink 作业 ---
$realtimeReady = $false
$RealtimeActiveGroup = $RealtimeGroup
$flinkWindowSql = if ($RealtimeSlotSeconds -gt 0) { "/opt/flink/sql/window-compressed.sql" } else { "/opt/flink/sql/window.sql" }
if ($useRealtime) {
    Write-Step "实时链路（1/2）重置回放状态并提交 Flink 作业"
    if ($SkipDocker) {
        Write-WarnMsg "-WithRealtime 与 -SkipDocker 同时使用：不检查 Docker，仅尝试连接已有 Flink。"
    }
    if (-not $SkipDocker) {
        Write-Host "  等待 evcharging-broker 就绪并对齐 Kafka topic 分区..." -ForegroundColor Gray
        $brokerHealthy = $false
        for ($i = 0; $i -lt 30; $i++) {
            $inspect = Invoke-NativeText -FilePath "docker" -Arguments @(
                "inspect", "--format", "{{if .State.Health}}{{.State.Health.Status}}{{else}}{{.State.Status}}{{end}}", "evcharging-broker"
            )
            $brokerStatus = $inspect.Output.Trim()
            if ($brokerStatus -eq "healthy") {
                $brokerHealthy = $true
                break
            }
            Start-Sleep -Seconds 2
        }
        if ($brokerHealthy) {
            $topicsCheck = Invoke-NativeText -FilePath $VenvPython -Arguments @(
                "-B", (Join-Path $RepoRoot "infra\realtime\kafka_topics_ok.py"), "--bootstrap", "localhost:9092"
            )
            if ($topicsCheck.ExitCode -eq 0) {
                Write-Ok "Kafka topics 已就绪（跳过容器化 kafka-init）"
            } else {
                $kafkaInit = Invoke-NativeText -FilePath "docker" -Arguments @(
                    "compose", "--profile", "realtime", "run", "--rm", "-T", "--no-deps", "kafka-init"
                )
                $kafkaInit.Output -split "`r?`n" | Where-Object { $_ -ne "" } | ForEach-Object {
                    Write-Host "  $_" -ForegroundColor DarkGray
                }
                if ($kafkaInit.ExitCode -eq 0) {
                    Write-Ok "Kafka topics 已对齐（cpw-vehicle/power/window-agg=6 分区，cpw-alert=3 分区）"
                } else {
                    Write-WarnMsg "Kafka topic 初始化返回码 $($kafkaInit.ExitCode)，将按现有分区继续"
                }
            }
        } else {
            Write-WarnMsg "evcharging-broker 未在 60 秒内就绪，跳过 topic 分区初始化"
        }
    }

    $flinkReady = $false
    for ($i = 0; $i -lt 30; $i++) {
        try {
            $null = Invoke-RestMethod -Uri "http://localhost:8081/overview" -TimeoutSec 2
            $flinkReady = $true
            break
        } catch {
            Start-Sleep -Seconds 2
        }
    }
    if (-not $flinkReady) {
        Write-WarnMsg "Flink REST (http://localhost:8081) 未就绪，跳过实时作业提交/消费者/生成器。请确认 Docker 实时栈已启动。"
    } else {
        $realtimeReady = $true
        if (-not $ResumeReplay) {
            Write-Host "  重置实时回放状态（Flink 作业 / 消费组 / rt_* 表）..." -ForegroundColor Gray
            $cancelled = Cancel-FlinkWindowJobs
            if ($cancelled -gt 0) {
                Write-Ok "已取消旧 Flink 作业 ($cancelled 个)"
            }
            Clear-FlinkCheckpoints
            if (Remove-KafkaGroup $RealtimeGroup) {
                Write-Ok "消费组 $RealtimeGroup 已删除（将以 latest 重新开始）"
            } else {
                $RealtimeActiveGroup = "$RealtimeGroup-r" + (Get-Date -Format "yyyyMMddHHmmss")
                Write-WarnMsg "消费组 $RealtimeGroup 删除失败（可能仍有旧成员），本轮改用新消费组 $RealtimeActiveGroup"
            }
            $resetArgs = @("-B", "infra\realtime\reset_realtime.py")
            if ($ResetRealtimeRules) { $resetArgs += "--reset-rules" }
            Push-Location $RepoRoot
            try {
                & $VenvPython @resetArgs
            } finally {
                Pop-Location
            }
            if ($LASTEXITCODE -ne 0) {
                Write-ErrMsg "清空 rt_* 实时表失败，无法开始新一轮回放（请检查 MySQL 连接与权限）"
                exit 1
            }
            if ($ResetRealtimeRules) {
                Write-Ok "rt_* 实时表已清空（rt_rule_config 恢复种子默认）"
            } else {
                Write-Ok "rt_* 实时表已清空（rt_rule_config 保留当前阈值/开关）"
            }
            Write-Host "  正在提交 Flink SQL: $flinkWindowSql ..." -ForegroundColor Gray
            if (Submit-FlinkWindowSql $flinkWindowSql) {
                Write-Ok "Flink 作业已 RUNNING ($flinkWindowSql)"
            } else {
                Write-WarnMsg "Flink 作业提交后未变为 RUNNING，跳过消费者/生成器启动；请查看 tmp\flink-submit.log"
                $realtimeReady = $false
            }
        } else {
            $running = @(Get-FlinkActiveWindowJobs | Where-Object { $_.state -eq "RUNNING" })
            if ($running.Count -eq 0) {
                Write-Host "  续播模式：未检测到运行中的窗口作业，正在提交 Flink SQL: $flinkWindowSql ..." -ForegroundColor Gray
                if (Submit-FlinkWindowSql $flinkWindowSql) {
                    Write-Ok "Flink 作业已 RUNNING ($flinkWindowSql)"
                } else {
                    Write-WarnMsg "Flink 作业提交后未变为 RUNNING，跳过消费者/生成器启动；请查看 tmp\flink-submit.log"
                    $realtimeReady = $false
                }
            } else {
                if (@($running | Where-Object { $_.name -notmatch 'cpw_window_run_v2' }).Count -gt 0) {
                    Write-WarnMsg "检测到旧版 Flink 窗口作业，保留正在运行的进程。新生成器需要 run_id 和 tick_count，请在当前回放结束后去掉 -ResumeReplay 启动新一轮。"
                    $realtimeReady = $false
                } else {
                    Write-Ok "续播模式：保留现有 Flink 作业 / 消费组 / rt_* 表（跳过重置）"
                }
            }
        }
    }
}

# --- 4.5 实时消费者 + 实时回放生成器（需 useRealtime 且 Flink 就绪） ---
$consumerPid = $null
$generatorPid = $null
if ($useRealtime -and $realtimeReady) {
    Write-Step "实时链路（2/2）启动消费者与实时回放生成器"
    $consumerStopFile = Join-Path $TmpDir "realtime_consumer.stop"
    $existingConsumer = @(Get-CimInstance Win32_Process -Filter "Name='python.exe'" -ErrorAction SilentlyContinue |
        Where-Object { $_.CommandLine -match 'consume_window_agg\.py' })
    if ($existingConsumer.Count -gt 0) {
        Write-WarnMsg "检测到已有实时消费者 (PID: $($existingConsumer.ProcessId -join ','))，跳过重复启动"
    } else {
        $consumerCmd = @"
`$Host.UI.RawUI.WindowTitle = 'EVcharging Realtime Consumer'
Set-Location -LiteralPath '$RepoRoot'
& '$VenvPython' infra\realtime\consume_window_agg.py --bootstrap localhost:9092 --group-id $RealtimeActiveGroup --offset-reset latest --stop-file '$consumerStopFile'
"@
        $consumerProc = Start-Process -FilePath "powershell.exe" `
            -ArgumentList @("-NoExit", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", $consumerCmd) `
            -WorkingDirectory $RepoRoot `
            -PassThru
        $consumerPid = $consumerProc.Id
        Write-Ok "已在新窗口拉起实时消费者 (PID: $consumerPid, group=$RealtimeActiveGroup, offset-reset=latest)"
        Start-Sleep -Milliseconds 500
        if (Wait-KafkaConsumerReady -Group $RealtimeActiveGroup -TimeoutSec 20) {
            Write-Ok "消费者已加入消费组 $RealtimeActiveGroup 并分配到分区"
        } else {
            Write-WarnMsg "消费组 $RealtimeActiveGroup 尚未分配分区，暂不启动生成器，避免丢失首窗和运行标记。请检查消费者窗口。"
            $realtimeReady = $false
        }
    }
    $existingGenerator = @(Get-CimInstance Win32_Process -Filter "Name='python.exe'" -ErrorAction SilentlyContinue |
        Where-Object { $_.CommandLine -match 'gen_10s_stream\.py' })
    if (-not $realtimeReady) {
        Write-WarnMsg "实时链路未就绪，跳过启动新生成器"
    } elseif ($existingGenerator.Count -gt 0) {
        Write-WarnMsg "检测到已有实时回放生成器 (PID: $($existingGenerator.ProcessId -join ','))，跳过重复启动"
    } else {
        if ($RealtimeSlotSeconds -gt 0) {
            $generatorPaceArgs = "--slot-seconds $RealtimeSlotSeconds --compact-ticks 6"
            $replayModeLabel = "压缩回放 ${RealtimeSlotSeconds}s/时段 (x$([Math]::Round(900 / $RealtimeSlotSeconds, 1)))"
        } else {
            $generatorPaceArgs = "--realtime --interval 10"
            $replayModeLabel = "真实 1x 节拍"
        }
        $generatorCmd = @"
`$Host.UI.RawUI.WindowTitle = 'EVcharging Live Replay Generator'
Set-Location -LiteralPath '$RepoRoot'
& '$VenvPython' realtime\gen_10s_stream.py --slots $RealtimeSlots --only $RealtimeOnly --bootstrap localhost:9092 $generatorPaceArgs
"@
        $generatorProc = Start-Process -FilePath "powershell.exe" `
            -ArgumentList @("-NoExit", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", $generatorCmd) `
            -WorkingDirectory $RepoRoot `
            -PassThru
        $generatorPid = $generatorProc.Id
        Write-Ok "已在新窗口拉起实时回放生成器 (PID: $generatorPid, slots=$RealtimeSlots, only=$RealtimeOnly, $replayModeLabel)"
    }
}

# 保存本次拉起的 PID 以便 -Stop 一键关闭
if ($backendPid -or $frontendPid -or $consumerPid -or $generatorPid) {
    if (-not (Test-Path -LiteralPath $TmpDir)) {
        New-Item -ItemType Directory -Path $TmpDir -Force | Out-Null
    }
    $pidRecord = [ordered]@{
        started_at               = (Get-Date -Format "o")
        backend_pid              = $backendPid
        frontend_pid             = $frontendPid
        consumer_pid             = $consumerPid
        generator_pid            = $generatorPid
        realtime_group           = $RealtimeActiveGroup
        realtime_slot_seconds    = $RealtimeSlotSeconds
        realtime_resume          = [bool]$ResumeReplay
    }
    $pidRecord | ConvertTo-Json | Set-Content -LiteralPath $PidFile -Encoding UTF8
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
if ($useRealtime -and $realtimeReady) {
    if ($RealtimeSlotSeconds -gt 0) {
        $summaryMode = "压缩回放 $RealtimeSlotSeconds 秒/时段 (x$([Math]::Round(900 / $RealtimeSlotSeconds, 1)))"
    } else {
        $summaryMode = "真实 1x 节拍"
    }
    $summaryReset = if ($ResumeReplay) { "续播（未重置）" } else { "新一轮（已重置 Flink/消费组/rt_*）" }
    Write-Host "  实时回放：$summaryMode | slots=$RealtimeSlots | group=$RealtimeActiveGroup | $summaryReset" -ForegroundColor Gray
}
Write-Host "  当前入口：$frontendUrl" -ForegroundColor Yellow
Write-Host "  停止服务：.\start.ps1 -Stop（加 -StopDocker 一并停容器）" -ForegroundColor Gray
Write-Host "============================================================" -ForegroundColor Green

