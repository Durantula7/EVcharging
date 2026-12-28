<#
.SYNOPSIS
    EVcharging 首次启动一键初始化脚本（Windows PowerShell 5.1+）。

.DESCRIPTION
    自动完成新 clone 环境所需的一次性准备：
      1. 挂载/检查原始数据 01-数据
      2. 创建 Python .venv 并安装后端依赖
      3. 创建并检查 .env（自动处理 3306 端口冲突）
      4. 安装前端依赖并生成前端演示缓存
      5. 下载 Flink Kafka Connector JAR（默认实时链路需要）
      6. 启动 Docker MySQL、执行 bootstrap_db / build_all_tables / forecast import
      7. 完成后自动调用 start.ps1 启动完整默认链路（可用 -NoStart 关闭）

.EXAMPLE
    .\setup.bat
    默认：初始化 7 天数据、下载 Flink JAR、初始化 MySQL，然后自动启动完整实时链路。

.EXAMPLE
    .\setup.bat -RawDataDir "D:\course\01-数据"
    首次运行且尚未挂载 01-数据 时，自动创建 junction 挂载到仓库根目录。

.EXAMPLE
    .\setup.bat -Dates 20260907
    只灌演示日 2026-09-07（约 1 分钟），默认 all 为 7 天全量（约 5-6 分钟）。

.EXAMPLE
    .\setup.bat -NoRealtime -Page forecast
    不启动实时链路、不下载 Flink JAR，只初始化 MySQL/离线数据并打开预测页。

.EXAMPLE
    .\setup.bat -NoStart
    只完成初始化，不自动启动；随后双击 start.bat 即可。

.EXAMPLE
    .\setup.bat -Force
    忽略已完成标记，重新执行建表/灌数/导入预测。

.NOTES
    HBase / Hive 属于可选数据源，不在本脚本中初始化；默认 .env 为关闭状态，
    需要时按 README §2.6 准备。
#>
[CmdletBinding()]
param(
    [switch]$NoStart,
    [switch]$NoRealtime,
    [switch]$Force,
    [switch]$DryRun,
    [string]$Dates = "all",
    [string]$RawDataDir = "",
    [ValidateSet("chat", "history", "realtime", "forecast")]
    [string]$Page = "realtime",
    [string]$PythonExe = "python"
)

$ErrorActionPreference = "Stop"
$RepoRoot = Split-Path -Parent $MyInvocation.MyCommand.Path
$EnvFile = Join-Path $RepoRoot ".env"
$EnvExample = Join-Path $RepoRoot ".env.example"
$TmpDir = Join-Path $RepoRoot "tmp"
$Marker = Join-Path $TmpDir "setup-complete.flag"
$VenvDir = Join-Path $RepoRoot ".venv"
$VenvPython = Join-Path $VenvDir "Scripts\python.exe"
$FrontendDir = Join-Path $RepoRoot "frontend"
$RawDir = Join-Path $RepoRoot "01-数据"
$JarDir = Join-Path $RepoRoot "infra\flink\lib"
$JarPath = Join-Path $JarDir "flink-sql-connector-kafka-3.3.0-1.20.jar"
$JarUrl = "https://repo1.maven.org/maven2/org/apache/flink/flink-sql-connector-kafka/3.3.0-1.20/flink-sql-connector-kafka-3.3.0-1.20.jar"
$DemoDate = "2026-09-07"
$DemoDir = Join-Path $FrontendDir "tmp\demo\$DemoDate"

function Write-Step([string]$Message) {
    Write-Host ""
    Write-Host "==> $Message" -ForegroundColor Cyan
}
function Write-Ok([string]$Message) {
    Write-Host "  [OK] $Message" -ForegroundColor Green
}
function Write-WarnMsg([string]$Message) {
    Write-Host "  [WARN] $Message" -ForegroundColor Yellow
}
function Invoke-Checked {
    param(
        [Parameter(Mandatory = $true)][string]$Exe,
        [Parameter(Mandatory = $true)][string[]]$Arguments,
        [Parameter(Mandatory = $true)][string]$Label
    )
    Write-Host "  [run] $Label" -ForegroundColor DarkGray
    & $Exe @Arguments
    if ($LASTEXITCODE -ne 0) {
        throw "$Label 失败（退出码 $LASTEXITCODE）"
    }
}
function Test-PortListening([int]$Port) {
    $conn = Get-NetTCPConnection -LocalPort $Port -State Listen -ErrorAction SilentlyContinue
    return [bool]$conn
}
function Test-ContainerRunning([string]$Name) {
    $out = & docker inspect --format '{{.State.Running}}' $Name 2>$null
    if ($LASTEXITCODE -ne 0) { return $false }
    return (($out | Out-String).Trim() -eq "true")
}
function Get-DotEnvValue {
    param([string]$Path, [string]$Key, [string]$Default = "")
    if (-not (Test-Path -LiteralPath $Path)) { return $Default }
    $pattern = '^\s*' + [regex]::Escape($Key) + '\s*=\s*(.*)\s*$'
    foreach ($line in [System.IO.File]::ReadAllLines($Path, [System.Text.Encoding]::UTF8)) {
        $trimmed = $line.Trim()
        if ($trimmed.StartsWith("#") -or $trimmed.Length -eq 0) { continue }
        if ($trimmed -match $pattern) {
            $value = $matches[1].Trim()
            if (($value.StartsWith('"') -and $value.EndsWith('"')) -or ($value.StartsWith("'") -and $value.EndsWith("'"))) {
                $value = $value.Substring(1, $value.Length - 2)
            }
            return $value
        }
    }
    return $Default
}
function Set-DotEnvValue {
    param([string]$Path, [string]$Key, [string]$Value)
    $lines = @()
    if (Test-Path -LiteralPath $Path) {
        $lines = [System.IO.File]::ReadAllLines($Path, [System.Text.Encoding]::UTF8)
    }
    $pattern = '^\s*' + [regex]::Escape($Key) + '\s*='
    $replaced = $false
    $updated = New-Object System.Collections.Generic.List[string]
    foreach ($line in $lines) {
        if (-not $line.Trim().StartsWith("#") -and $line -match $pattern) {
            $updated.Add("$Key=$Value")
            $replaced = $true
        } else {
            $updated.Add($line)
        }
    }
    if (-not $replaced) {
        $updated.Add("$Key=$Value")
    }
    $enc = New-Object System.Text.UTF8Encoding($false)
    [System.IO.File]::WriteAllLines($Path, $updated.ToArray(), $enc)
}
function Start-DockerIfNeeded {
    $dockerCmd = Get-Command docker -ErrorAction SilentlyContinue
    if (-not $dockerCmd) {
        throw "未找到 docker CLI，请先安装并启动 Docker Desktop。"
    }
    & docker info --format '{{.ServerVersion}}' *> $null
    if ($LASTEXITCODE -eq 0) { return }
    Write-WarnMsg "Docker 引擎未运行，尝试启动 Docker Desktop..."
    $desktop = Join-Path $env:ProgramFiles 'Docker\Docker\Docker Desktop.exe'
    if (Test-Path -LiteralPath $desktop) {
        Start-Process -FilePath $desktop -ArgumentList '--minimized' -WindowStyle Hidden
    }
    for ($i = 0; $i -lt 45; $i++) {
        Start-Sleep -Seconds 2
        & docker info --format '{{.ServerVersion}}' *> $null
        if ($LASTEXITCODE -eq 0) {
            Write-Ok "Docker 引擎已就绪"
            return
        }
    }
    throw "Docker 引擎未运行，请先打开 Docker Desktop 等待就绪后重试。"
}
function Ensure-RawData {
    $probeFile = Join-Path $RawDir "dim\sh_grid_500m.csv"
    if (Test-Path -LiteralPath $probeFile) {
        Write-Ok "原始数据已就绪：$RawDir"
        return
    }
    $candidate = $RawDataDir
    if (-not $candidate) {
        $parent = Split-Path -Parent $RepoRoot
        $guesses = @(
            (Join-Path $parent "电力系统数据分析综合实践\01-数据"),
            (Join-Path $parent "01-数据")
        )
        foreach ($guess in $guesses) {
            if (Test-Path -LiteralPath (Join-Path $guess "dim\sh_grid_500m.csv")) {
                $candidate = $guess
                break
            }
        }
    }
    if (-not $candidate -or -not (Test-Path -LiteralPath (Join-Path $candidate "dim\sh_grid_500m.csv"))) {
        throw "未找到原始数据 01-数据。请先获取课程原始数据目录，然后运行：.\setup.ps1 -RawDataDir '<原始数据目录>'（目录内应包含 dim\sh_grid_500m.csv 等 4 个 DIM 与 ods\power|pile|vehicle）"
    }
    if (Test-Path -LiteralPath $RawDir) {
        throw "仓库根目录已存在 01-数据，但缺少 dim\sh_grid_500m.csv；请检查该目录/联接是否完整，或删除后重试。"
    }
    $rawFull = (Resolve-Path -LiteralPath $candidate).Path
    & cmd.exe /c mklink /J "$RawDir" "$rawFull" | Out-Null
    if ($LASTEXITCODE -ne 0 -or -not (Test-Path -LiteralPath $probeFile)) {
        throw "创建 01-数据 junction 失败；请手动执行：cmd /c mklink /J `"$RawDir`" `"$rawFull`""
    }
    Write-Ok "已挂载原始数据：$RawDir -> $rawFull"
}
function Ensure-Venv {
    if (-not (Test-Path -LiteralPath $VenvPython)) {
        $py = Get-Command $PythonExe -ErrorAction SilentlyContinue
        if (-not $py) {
            throw "未找到 Python 命令 '$PythonExe'，请先安装 Python 3.10+ 并加入 PATH。"
        }
        Invoke-Checked -Exe $py.Source -Arguments @("-m", "venv", $VenvDir) -Label "创建 Python 虚拟环境 .venv"
        Invoke-Checked -Exe $VenvPython -Arguments @("-m", "pip", "install", "-U", "pip") -Label "升级 pip"
    }
    & $VenvPython -B -c "import fastapi, uvicorn, pymysql, sqlglot, openai, langgraph, confluent_kafka, pyhive, happybase, thrift, pandas, numpy, pytest" *> $null
    if ($LASTEXITCODE -ne 0) {
        $requirements = Join-Path $RepoRoot "backend\requirements.txt"
        Invoke-Checked -Exe $VenvPython -Arguments @("-m", "pip", "install", "-r", $requirements) -Label "安装后端依赖"
    } else {
        Write-Ok "Python 依赖已就绪"
    }
}
function Ensure-EnvFile {
    if (-not (Test-Path -LiteralPath $EnvFile)) {
        Copy-Item -LiteralPath $EnvExample -Destination $EnvFile
        Write-Ok "已从 .env.example 创建 .env（本地开发可直接使用默认值；正式使用前请修改数据库密码与模型配置）"
    } else {
        Write-Ok ".env 已存在，保留现有配置"
    }
    $hostPortText = Get-DotEnvValue -Path $EnvFile -Key "MYSQL_HOST_PORT" -Default "3306"
    $clientPortText = Get-DotEnvValue -Path $EnvFile -Key "MYSQL_PORT" -Default "3306"
    $hostPort = 0
    $clientPort = 0
    if (-not [int]::TryParse($hostPortText, [ref]$hostPort) -or -not [int]::TryParse($clientPortText, [ref]$clientPort)) {
        throw ".env 中 MYSQL_HOST_PORT / MYSQL_PORT 不是合法端口号"
    }
    if ($hostPort -ne $clientPort) {
        throw ".env 中 MYSQL_HOST_PORT ($hostPort) 与 MYSQL_PORT ($clientPort) 不一致；请改为相同端口后重试。"
    }
    if ((Test-PortListening $hostPort) -and -not (Test-ContainerRunning "evcharging-mysql")) {
        $newPort = $hostPort + 1
        while (Test-PortListening $newPort) { $newPort++ }
        Write-WarnMsg "检测到端口 $hostPort 被占用，已自动将 .env 的 MYSQL_HOST_PORT / MYSQL_PORT 改为 $newPort"
        Set-DotEnvValue -Path $EnvFile -Key "MYSQL_HOST_PORT" -Value "$newPort"
        Set-DotEnvValue -Path $EnvFile -Key "MYSQL_PORT" -Value "$newPort"
        $hostPort = $newPort
    }
    $hbase = Get-DotEnvValue -Path $EnvFile -Key "HBASE_ENABLED" -Default "false"
    $hive = Get-DotEnvValue -Path $EnvFile -Key "HIVE_ENABLED" -Default "false"
    if ($hbase -eq "true" -or $hive -eq "true") {
        Write-WarnMsg "检测到 .env 开启了 HBASE_ENABLED/HIVE_ENABLED；如未按 README §2.6 初始化对应容器，启动后相关状态会显示 degraded（HBase 会自动回退 MySQL）"
    }
    return $hostPort
}
function Ensure-Frontend {
    $npm = Get-Command "npm.cmd" -ErrorAction SilentlyContinue
    if (-not $npm) {
        $npm = Get-Command "npm" -ErrorAction SilentlyContinue
    }
    if (-not $npm) {
        throw "未找到 npm，请先安装 Node.js 并加入 PATH。"
    }
    if (-not (Test-Path -LiteralPath (Join-Path $FrontendDir "node_modules"))) {
        Push-Location $FrontendDir
        try {
            Invoke-Checked -Exe $npm.Source -Arguments @("ci") -Label "安装前端依赖（npm ci）"
        } finally {
            Pop-Location
        }
    } else {
        Write-Ok "前端依赖已就绪（frontend\node_modules）"
    }
    if (-not (Test-Path -LiteralPath $DemoDir)) {
        Push-Location $FrontendDir
        try {
            Invoke-Checked -Exe $VenvPython -Arguments @("scripts\prepare_demo.py", "--days", "7", "1", "2", "3", "4", "5", "6") -Label "生成前端演示缓存 (prepare_demo.py)"
            Invoke-Checked -Exe $VenvPython -Arguments @("scripts\forecast_preview.py") -Label "生成预测预览缓存 (forecast_preview.py)"
        } finally {
            Pop-Location
        }
    } else {
        Write-Ok "前端演示缓存已就绪（frontend\tmp\demo）"
    }
}
function Ensure-FlinkJar {
    if ((Test-Path -LiteralPath $JarPath) -and ((Get-Item -LiteralPath $JarPath).Length -gt 100000)) {
        Write-Ok "Flink Kafka Connector JAR 已就绪"
        return
    }
    $curl = Get-Command curl.exe -ErrorAction SilentlyContinue
    if (-not $curl) {
        throw "未找到 curl.exe，无法下载 Flink Kafka Connector JAR；请手动下载到：$JarPath"
    }
    New-Item -ItemType Directory -Force -Path $JarDir | Out-Null
    Remove-Item -LiteralPath $JarPath -Force -ErrorAction SilentlyContinue
    Invoke-Checked -Exe $curl.Source -Arguments @("--ssl-no-revoke", "-L", "--fail", "-o", $JarPath, $JarUrl) -Label "下载 Flink Kafka Connector JAR"
    if (-not (Test-Path -LiteralPath $JarPath) -or (Get-Item -LiteralPath $JarPath).Length -le 0) {
        throw "Flink Kafka Connector JAR 下载失败或文件为空：$JarPath"
    }
}
function Ensure-MySQLAndData {
    param([int]$MysqlPort)
    Remove-Item Env:MYSQL_PASSWORD -ErrorAction SilentlyContinue
    Remove-Item Env:MYSQL_ROOT_PASSWORD -ErrorAction SilentlyContinue
    Push-Location $RepoRoot
    try {
        Write-Step "启动 Docker MySQL（宿主机端口 $MysqlPort）"
        Invoke-Checked -Exe "docker" -Arguments @("compose", "up", "-d", "mysql") -Label "docker compose up -d mysql"
        $mapped = (& docker port "evcharging-mysql" 3306 2>$null | Out-String).Trim()
        if ($mapped -notmatch ":$MysqlPort(\s|$)") {
            Write-WarnMsg "检测到 evcharging-mysql 端口映射与 .env 不一致，按 .env 重建容器..."
            Invoke-Checked -Exe "docker" -Arguments @("compose", "up", "-d", "--force-recreate", "mysql") -Label "重建 evcharging-mysql"
        }
        $healthy = $false
        for ($i = 0; $i -lt 60; $i++) {
            $status = (& docker inspect --format '{{if .State.Health}}{{.State.Health.Status}}{{else}}{{.State.Status}}{{end}}' "evcharging-mysql" 2>$null | Out-String).Trim()
            if ($status -eq "healthy") {
                $healthy = $true
                break
            }
            Start-Sleep -Seconds 2
        }
        if (-not $healthy) {
            throw "等待 evcharging-mysql 健康就绪超时；请运行 docker logs --tail 50 evcharging-mysql 排查。"
        }
        Write-Ok "evcharging-mysql 已就绪（127.0.0.1:$MysqlPort）"

        Write-Step "初始化 MySQL 库表（bootstrap_db.py）"
        Invoke-Checked -Exe $VenvPython -Arguments @("-B", "infra\etl\bootstrap_db.py") -Label "bootstrap_db.py（建库/建表/规则/只读账号）"
        if ($Force -or -not (Test-Path -LiteralPath $Marker)) {
            Write-Step "灌入离线数据并导入预测（dates=$Dates）"
            Invoke-Checked -Exe $VenvPython -Arguments @("-B", "infra\etl\build_all_tables.py", "--dates", $Dates) -Label "build_all_tables.py --dates $Dates（处理 CSV → dws_panel/ADS）"
            Invoke-Checked -Exe $VenvPython -Arguments @("-B", "scripts\forecast\import_bundle.py") -Label "导入预测快照 import_bundle.py"
            Invoke-Checked -Exe $VenvPython -Arguments @("-B", "scripts\forecast\import_bundle.py", "--verify-only") -Label "校验预测快照"
            New-Item -ItemType Directory -Force -Path $TmpDir | Out-Null
            Set-Content -LiteralPath $Marker -Value ("dates=$Dates") -Encoding ASCII
            Write-Ok "首次数据初始化完成（标记文件：tmp\setup-complete.flag）"
        } else {
            Write-Ok "检测到已完成初始化标记 tmp\setup-complete.flag，跳过重复灌数（重灌请加 -Force）"
        }
    } finally {
        Pop-Location
    }
}
function Invoke-StartApp {
    $startScript = Join-Path $RepoRoot "start.ps1"
    $startArgs = @()
    if ($Page) {
        $startArgs += "-Page"
        $startArgs += $Page
    }
    if ($NoRealtime) {
        $startArgs += "-NoRealtime"
    }
    Write-Step "启动 EVcharging（start.ps1）"
    & $startScript @startArgs
    exit $LASTEXITCODE
}

if ($DryRun) {
    Write-Host "[DryRun] 首次初始化脚本将执行：" -ForegroundColor Cyan
    Write-Host "  1) 检查/挂载 01-数据（可传 -RawDataDir）"
    Write-Host "  2) 创建/检查 .venv 与后端依赖"
    Write-Host "  3) 创建/检查 .env（端口冲突自动改用空闲端口）"
    Write-Host "  4) npm ci + 生成 frontend\tmp\demo 演示缓存"
    Write-Host "  5) 下载 Flink Kafka Connector JAR（-NoRealtime 时跳过）"
    Write-Host "  6) docker compose up -d mysql + bootstrap_db.py + build_all_tables.py --dates $Dates + import_bundle.py"
    Write-Host "  7) 写入 tmp\setup-complete.flag 并调用 start.ps1（-NoStart 时跳过）"
    Write-Host "  RepoRoot=$RepoRoot  Dates=$Dates  NoRealtime=$NoRealtime  NoStart=$NoStart  Force=$Force"
    exit 0
}

Set-Location -LiteralPath $RepoRoot

$alreadyPrepared = (
    (Test-Path -LiteralPath $Marker) -and
    (Test-Path -LiteralPath $VenvPython) -and
    (Test-Path -LiteralPath (Join-Path $FrontendDir "node_modules")) -and
    (Test-Path -LiteralPath $EnvFile)
)
if ($alreadyPrepared -and -not $Force) {
    Write-Step "检测到已完成首次初始化"
    Write-Ok "跳过环境/数据准备；如需重新初始化请加 -Force"
    if ($NoStart) {
        Write-Ok "未指定启动（-NoStart）；后续双击 start.bat 或运行 .\start.ps1"
        exit 0
    }
    Invoke-StartApp
}

Write-Host "============================================================" -ForegroundColor DarkCyan
Write-Host "  EVcharging 首次初始化（一键脚本）" -ForegroundColor White
Write-Host "  仓库: $RepoRoot" -ForegroundColor Gray
Write-Host "  数据范围: $Dates（all = 7 天全量；20260907 = 演示日）" -ForegroundColor Gray
Write-Host "============================================================" -ForegroundColor DarkCyan

Start-DockerIfNeeded
Ensure-RawData
Ensure-Venv
$mysqlPort = Ensure-EnvFile
Ensure-Frontend
if (-not $NoRealtime) {
    Ensure-FlinkJar
} else {
    Write-WarnMsg "已指定 -NoRealtime：跳过 Flink Connector JAR 下载（使用 start.ps1 -NoRealtime 不启动实时链路）"
}
Ensure-MySQLAndData -MysqlPort $mysqlPort

Write-Step "首次初始化全部完成"
if ($NoStart) {
    Write-Ok "现在可以双击 start.bat 或运行 .\start.ps1 启动系统"
    if ($NoRealtime) {
        Write-Host "  仅 MySQL + 前后端：.\start.ps1 -NoRealtime -Page $Page" -ForegroundColor DarkGray
    } else {
        Write-Host "  默认完整实时链路：.\start.ps1 -Page $Page" -ForegroundColor DarkGray
    }
    exit 0
}
Invoke-StartApp
