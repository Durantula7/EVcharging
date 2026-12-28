<#
.SYNOPSIS
    EVcharging 首次启动一键初始化脚本（Windows PowerShell 5.1+）。

.DESCRIPTION
    自动完成新 clone 环境所需的一次性准备，并始终确保 MySQL 中具备全部 7 天离线数据：
      1. 挂载/检查原始数据 01-数据
      2. 创建 Python .venv 并安装后端依赖（已有 .venv 保留，仅缺依赖时安装）
      3. 创建并检查 .env（已有 .env 原样保留，不修改；仅新建 .env 时自动处理端口冲突）
      4. 安装前端依赖并生成前端演示缓存（已有 node_modules / tmp/demo 保留）
      5. 下载 Flink Kafka Connector JAR（默认实时链路需要；-NoRealtime 时跳过）
      6. 启动 Docker MySQL，执行 bootstrap_db.py（CREATE IF NOT EXISTS，非破坏性）
      7. 校验 MySQL 中 2026-09-01 ~ 2026-09-07 全部 7 天 dws_panel + ADS 完整性；
         只补齐缺失/不完整的日期，完整日期已有数据不覆写；除非显式传入 -Force
      8. 导入/校验预测快照（已有批次不覆盖），完成后自动调用 start.ps1 启动系统

.EXAMPLE
    .\setup.bat
    默认：初始化/校验全部 7 天数据、下载 Flink JAR、初始化 MySQL，然后自动启动完整实时链路。

.EXAMPLE
    .\setup.bat -RawDataDir "D:\course\01-数据"
    首次运行且尚未挂载 01-数据 时，自动创建 junction 挂载到仓库根目录。

.EXAMPLE
    .\setup.bat -NoRealtime -Page forecast
    不启动实时链路、不下载 Flink JAR，只初始化 MySQL/离线数据并打开预测页。

.EXAMPLE
    .\setup.bat -NoStart
    只完成初始化与校验，不自动启动；随后双击 start.bat 即可。

.EXAMPLE
    .\setup.bat -Force
    强制重新灌入全部 7 天离线数据（会删除并重写这些日期的 dws/ADS 分区；不修改 .env）。

.NOTES
    - HBase / Hive 属于可选数据源，不在本脚本中初始化；默认 .env 为关闭状态，
      需要时按 README §2.6 准备。
    - 默认不会修改已存在的 .env，也不会在数据完整时重跑 ETL 覆写已有日期数据。
#>
[CmdletBinding()]
param(
    [switch]$NoStart,
    [switch]$NoRealtime,
    [switch]$Force,
    [switch]$DryRun,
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
$VenvDir = Join-Path $RepoRoot ".venv"
$VenvPython = Join-Path $VenvDir "Scripts\python.exe"
$FrontendDir = Join-Path $RepoRoot "frontend"
$RawDir = Join-Path $RepoRoot "01-数据"
$JarDir = Join-Path $RepoRoot "infra\flink\lib"
$JarPath = Join-Path $JarDir "flink-sql-connector-kafka-3.3.0-1.20.jar"
$JarUrl = "https://repo1.maven.org/maven2/org/apache/flink/flink-sql-connector-kafka/3.3.0-1.20/flink-sql-connector-kafka-3.3.0-1.20.jar"
$DemoRoot = Join-Path $FrontendDir "tmp\demo"
$ExpectedDates = @(
    "2026-09-01", "2026-09-02", "2026-09-03", "2026-09-04",
    "2026-09-05", "2026-09-06", "2026-09-07"
)
# 每个日期必须达到的最少行数；缺任意一项即视为该日期未完整灌入。
$CoverageRules = [ordered]@{
    "dws_panel" = 480000
    "ads_kpi" = 1
    "ads_district_supply" = 16
    "ads_street_daily" = 226
    "ads_grid_heatmap" = 28110
    "ads_grid_gap" = 28110
    "ads_pile_structure" = 4
    "ads_quality" = 16
}
$DimRules = [ordered]@{
    "dim_grid" = 28110
    "dim_pile_info" = 56708
    "dim_station_info" = 11401
    "dim_grid_pile_profile" = 24416
}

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
function Invoke-Capture {
    param(
        [Parameter(Mandatory = $true)][string]$Exe,
        [Parameter(Mandatory = $true)][string[]]$Arguments
    )
    $prev = $ErrorActionPreference
    $ErrorActionPreference = "Continue"
    try {
        $out = & $Exe @Arguments 2>&1 | Out-String
        $code = $LASTEXITCODE
    } finally {
        $ErrorActionPreference = $prev
    }
    return [pscustomobject]@{ Output = $out; ExitCode = $code }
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
    # 只在脚本刚新建的 .env 上调用（端口冲突自动改端口）；已存在的 .env 绝不重写。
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
function Test-RawDataset {
    param([string]$Root)
    if (-not (Test-Path -LiteralPath $Root)) { return $false }
    foreach ($f in @("sh_grid_500m.csv", "pile_info.csv", "station_info.csv", "grid_pile_profile.csv")) {
        if (-not (Test-Path -LiteralPath (Join-Path $Root "dim\$f"))) { return $false }
    }
    foreach ($dateIso in $ExpectedDates) {
        $dt = $dateIso.Replace("-", "")
        if (-not (Test-Path -LiteralPath (Join-Path $Root "ods\power\dt=$dt\power_15min.csv"))) { return $false }
        if (-not (Test-Path -LiteralPath (Join-Path $Root "ods\pile\dt=$dt\charge_15min.csv"))) { return $false }
        $vehFlat = Join-Path $Root "ods\vehicle\dt=$dt\vehicle_15min.csv"
        $vehNested = Join-Path $Root "ods\vehicle\dt=$dt\dt=$dt\vehicle_15min.csv"
        if (-not (Test-Path -LiteralPath $vehFlat) -and -not (Test-Path -LiteralPath $vehNested)) { return $false }
    }
    return $true
}
function Ensure-RawData {
    if (Test-RawDataset -Root $RawDir) {
        Write-Ok "原始数据已就绪（4 个 DIM + 7 天 power/pile/vehicle ODS）：$RawDir"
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
            if (Test-RawDataset -Root $guess) {
                $candidate = $guess
                break
            }
        }
    }
    if (-not $candidate -or -not (Test-RawDataset -Root $candidate)) {
        throw "未找到完整原始数据 01-数据。需要 4 个 DIM（sh_grid_500m/pile_info/station_info/grid_pile_profile.csv）以及 20260901~20260907 每天的 power_15min.csv、charge_15min.csv、vehicle_15min.csv（vehicle 兼容 dt=dt 双层目录）。请运行：.\setup.ps1 -RawDataDir '<原始数据目录>'"
    }
    if (Test-Path -LiteralPath $RawDir) {
        throw "仓库根目录已存在 01-数据，但内容不完整（缺少 DIM 或某天 ODS CSV）；请检查该目录/联接是否完整，或删除后重试。"
    }
    $rawFull = (Resolve-Path -LiteralPath $candidate).Path
    & cmd.exe /c mklink /J "$RawDir" "$rawFull" | Out-Null
    if ($LASTEXITCODE -ne 0 -or -not (Test-RawDataset -Root $RawDir)) {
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
        Write-Ok "Python 依赖已就绪（保留已有 .venv）"
    }
}
function Ensure-EnvFile {
    $created = $false
    if (-not (Test-Path -LiteralPath $EnvFile)) {
        Copy-Item -LiteralPath $EnvExample -Destination $EnvFile
        $created = $true
        Write-Ok "已从 .env.example 创建 .env（本地开发可直接使用默认值；正式使用前请修改数据库密码与模型配置）"
    } else {
        Write-Ok ".env 已存在，原样保留（脚本不会修改已有 .env）"
    }
    $hostPortText = Get-DotEnvValue -Path $EnvFile -Key "MYSQL_HOST_PORT" -Default "3306"
    $clientPortText = Get-DotEnvValue -Path $EnvFile -Key "MYSQL_PORT" -Default "3306"
    $hostPort = 0
    $clientPort = 0
    if (-not [int]::TryParse($hostPortText, [ref]$hostPort) -or -not [int]::TryParse($clientPortText, [ref]$clientPort)) {
        throw ".env 中 MYSQL_HOST_PORT / MYSQL_PORT 不是合法端口号"
    }
    if ($hostPort -ne $clientPort) {
        if ($created) {
            Set-DotEnvValue -Path $EnvFile -Key "MYSQL_PORT" -Value "$hostPort"
            $clientPort = $hostPort
        } else {
            throw ".env 中 MYSQL_HOST_PORT ($hostPort) 与 MYSQL_PORT ($clientPort) 不一致；脚本不会修改已有 .env，请手动改为相同端口后重试。"
        }
    }
    if ((Test-PortListening $hostPort) -and -not (Test-ContainerRunning "evcharging-mysql")) {
        if (-not $created) {
            throw "检测到 .env 配置的 MySQL 端口 $hostPort 已被占用，但脚本不会修改已有 .env。请释放该端口，或手动修改 .env 的 MYSQL_HOST_PORT/MYSQL_PORT 后重试。"
        }
        $newPort = $hostPort + 1
        while (Test-PortListening $newPort) { $newPort++ }
        Write-WarnMsg "检测到端口 $hostPort 被占用，已自动将新建 .env 的 MYSQL_HOST_PORT / MYSQL_PORT 改为 $newPort"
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
    $frontendReady = (
        (Test-Path -LiteralPath (Join-Path $FrontendDir "node_modules")) -and
        (Test-Path -LiteralPath (Join-Path $FrontendDir "node_modules\vite\bin\vite.js"))
    )
    if (-not $frontendReady) {
        Push-Location $FrontendDir
        try {
            Invoke-Checked -Exe $npm.Source -Arguments @("ci") -Label "安装前端依赖（npm ci）"
        } finally {
            Pop-Location
        }
    } else {
        Write-Ok "前端依赖已就绪（保留已有 frontend\node_modules）"
    }
    $demoComplete = (Test-Path -LiteralPath (Join-Path $DemoRoot "2026-09-07\preview.data"))
    if ($demoComplete) {
        foreach ($d in $ExpectedDates) {
            if (-not (Test-Path -LiteralPath (Join-Path $DemoRoot "$d\day.data"))) {
                $demoComplete = $false
                break
            }
        }
    }
    if (-not $demoComplete) {
        Push-Location $FrontendDir
        try {
            # prepare_demo.py 需要全部 7 天源数据；输出到 frontend\tmp\demo
            Invoke-Checked -Exe $VenvPython -Arguments @("scripts\prepare_demo.py", "--days", "7", "1", "2", "3", "4", "5", "6") -Label "生成前端演示缓存 (prepare_demo.py，7 天)"
            Invoke-Checked -Exe $VenvPython -Arguments @("scripts\forecast_preview.py") -Label "生成预测预览缓存 (forecast_preview.py)"
        } finally {
            Pop-Location
        }
    } else {
        Write-Ok "前端演示缓存已就绪（7 天 day.data + preview.data 完整，保留已有 frontend\tmp\demo）"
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
function Get-DataCoverage {
    $probe = @'
import json, sys
sys.path.insert(0, 'backend')
from app.data_sources.mysql_repo import MySQLRepository
TABLES = [
    'dws_panel', 'ads_kpi', 'ads_district_supply', 'ads_street_daily',
    'ads_grid_heatmap', 'ads_grid_gap', 'ads_pile_structure', 'ads_quality',
]
out = {}
repo = MySQLRepository()
try:
    for table in TABLES:
        rows = repo.fetch_all(f'SELECT date, COUNT(*) AS n FROM {table} GROUP BY date')
        out[table] = {str(r['date'])[:10]: int(r['n']) for r in rows}
    out['dim_grid'] = int((repo.fetch_one('SELECT COUNT(*) AS n FROM dim_grid') or {}).get('n') or 0)
    out['dim_pile_info'] = int((repo.fetch_one('SELECT COUNT(*) AS n FROM dim_pile_info') or {}).get('n') or 0)
    out['dim_station_info'] = int((repo.fetch_one('SELECT COUNT(*) AS n FROM dim_station_info') or {}).get('n') or 0)
    out['dim_grid_pile_profile'] = int((repo.fetch_one('SELECT COUNT(*) AS n FROM dim_grid_pile_profile') or {}).get('n') or 0)
    out['ads_forecast'] = int((repo.fetch_one('SELECT COUNT(*) AS n FROM ads_forecast WHERE data_date = %s', ('2026-09-07',)) or {}).get('n') or 0)
    out['ads_forecast_series'] = int((repo.fetch_one('SELECT COUNT(*) AS n FROM ads_forecast_series') or {}).get('n') or 0)
    out['ads_forecast_metrics'] = int((repo.fetch_one('SELECT COUNT(*) AS n FROM ads_forecast_metrics') or {}).get('n') or 0)
finally:
    repo.close()
print(json.dumps(out, ensure_ascii=False))
'@
    $capture = Invoke-Capture -Exe $VenvPython -Arguments @("-B", "-c", $probe)
    if ($capture.ExitCode -ne 0) {
        throw "读取 MySQL 数据完整性失败：$($capture.Output.Trim())"
    }
    try {
        return ($capture.Output | ConvertFrom-Json)
    } catch {
        throw "解析 MySQL 数据完整性结果失败：$($capture.Output.Trim())"
    }
}
function Get-MissingDates {
    param($Coverage)
    $missing = New-Object System.Collections.Generic.List[string]
    foreach ($dimTable in $DimRules.Keys) {
        $dimCount = 0
        $dimProp = $Coverage.PSObject.Properties[$dimTable]
        if ($null -ne $dimProp -and $null -ne $dimProp.Value) { $dimCount = [int64]$dimProp.Value }
        if ($dimCount -lt [int64]$DimRules[$dimTable]) {
            return @($ExpectedDates)
        }
    }
    foreach ($date in $ExpectedDates) {
        $incomplete = $false
        foreach ($table in $CoverageRules.Keys) {
            $count = 0
            $tableProp = $Coverage.PSObject.Properties[$table]
            if ($null -ne $tableProp -and $null -ne $tableProp.Value) {
                $dateProp = $tableProp.Value.PSObject.Properties[$date]
                if ($null -ne $dateProp) { $count = [int64]$dateProp.Value }
            }
            if ($count -lt [int64]$CoverageRules[$table]) {
                $incomplete = $true
                break
            }
        }
        if ($incomplete) { $missing.Add($date) }
    }
    return @($missing)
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

        Write-Step "确保 MySQL 库表/只读账号（bootstrap_db.py，非破坏性）"
        Invoke-Checked -Exe $VenvPython -Arguments @("-B", "infra\etl\bootstrap_db.py") -Label "bootstrap_db.py（建库/建表/规则种子/只读账号）"

        $coverage = Get-DataCoverage
        $missingDates = Get-MissingDates -Coverage $coverage
        $forceRun = [bool]$Force
        if ($forceRun) {
            Write-Step "强制重灌全部 7 天离线数据（-Force，会覆盖这些日期的 dws/ADS 分区）"
            Invoke-Checked -Exe $VenvPython -Arguments @("-B", "infra\etl\build_all_tables.py", "--dates", "all") -Label "build_all_tables.py --dates all"
        } elseif ($missingDates.Count -gt 0) {
            # build_all_tables.py 的 --dates 接受 YYYYMMDD（或 all），这里转换后只补缺失日期
            $missingBuildDates = @()
            foreach ($d in $missingDates) { $missingBuildDates += $d.Replace("-", "") }
            $missingCsv = $missingBuildDates -join ","
            Write-Step "检测到缺失/不完整日期，仅补齐这些日期（完整日期已有数据不覆写）：$($missingDates -join ', ')"
            Invoke-Checked -Exe $VenvPython -Arguments @("-B", "infra\etl\build_all_tables.py", "--dates", $missingCsv) -Label "build_all_tables.py --dates $missingCsv"
        } else {
            Write-Ok "MySQL 已包含全部 7 天完整离线数据（2026-09-01 ~ 2026-09-07），跳过 ETL，不覆写已有数据"
        }

        if ($forceRun -or $missingDates.Count -gt 0) {
            $coverage = Get-DataCoverage
            $stillMissing = Get-MissingDates -Coverage $coverage
            if ($stillMissing.Count -gt 0) {
                throw "灌数后数据仍不完整，缺失/不完整日期：$($stillMissing -join ', ')"
            }
            Write-Ok "MySQL 全部 7 天离线数据完整性校验通过（dws_panel + 7 张 ADS + 4 张 DIM）"
        }

        Write-Step "导入/校验预测快照（已有批次不覆盖）"
        Invoke-Checked -Exe $VenvPython -Arguments @("-B", "scripts\forecast\import_bundle.py") -Label "导入预测快照 import_bundle.py"
        Invoke-Checked -Exe $VenvPython -Arguments @("-B", "scripts\forecast\import_bundle.py", "--verify-only") -Label "校验预测快照"
        $after = Get-DataCoverage
        $forecastCount = 0
        $forecastProp = $after.PSObject.Properties["ads_forecast"]
        if ($null -ne $forecastProp -and $null -ne $forecastProp.Value) {
            $forecastCount = [int64]$forecastProp.Value
        }
        $forecastSeries = 0
        $seriesProp = $after.PSObject.Properties["ads_forecast_series"]
        if ($null -ne $seriesProp -and $null -ne $seriesProp.Value) { $forecastSeries = [int64]$seriesProp.Value }
        $forecastMetrics = 0
        $metricsProp = $after.PSObject.Properties["ads_forecast_metrics"]
        if ($null -ne $metricsProp -and $null -ne $metricsProp.Value) { $forecastMetrics = [int64]$metricsProp.Value }
        if ($forecastCount -lt 480000 -or $forecastSeries -lt 1 -or $forecastMetrics -lt 1) {
            throw "预测数据不完整（ads_forecast=$forecastCount/期望>=480000, ads_forecast_series=$forecastSeries/期望>=1, ads_forecast_metrics=$forecastMetrics/期望>=1）；如库中已有不完整旧批次，请手动运行 .\.venv\Scripts\python.exe scripts\forecast\import_bundle.py --replace"
        }
        Write-Ok "预测数据已就绪（ads_forecast $forecastCount 行，series $forecastSeries 行，metrics $forecastMetrics 行）"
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
    Write-Host "  1) 检查/挂载 01-数据（4 DIM + 7 天 ODS 完整，可传 -RawDataDir）"
    Write-Host "  2) 创建/检查 .venv 与后端依赖（保留已有 .venv）"
    Write-Host "  3) 缺失时才创建 .env；已有 .env 原样保留（仅在新建 .env 时自动处理端口冲突）"
    Write-Host "  4) npm ci + 生成 frontend\tmp\demo 演示缓存（保留已有 node_modules/tmp）"
    Write-Host "  5) 下载 Flink Kafka Connector JAR（-NoRealtime 时跳过；已有则保留）"
    Write-Host "  6) docker compose up -d mysql + bootstrap_db.py（非破坏性）"
    Write-Host "  7) 校验全部 7 天（2026-09-01 ~ 2026-09-07）dws_panel/ADS 完整性；只补齐缺失日期，不覆写完整日期；-Force 才全量重灌"
    Write-Host "  8) 导入/校验预测快照（已有批次不覆盖）"
    Write-Host "  9) 完成后调用 start.ps1（-NoStart 时跳过）"
    Write-Host "  RepoRoot=$RepoRoot  NoRealtime=$NoRealtime  NoStart=$NoStart  Force=$Force"
    exit 0
}

Set-Location -LiteralPath $RepoRoot

Write-Host "============================================================" -ForegroundColor DarkCyan
Write-Host "  EVcharging 首次初始化（一键脚本）" -ForegroundColor White
Write-Host "  仓库: $RepoRoot" -ForegroundColor Gray
Write-Host "  数据范围: 全部 7 天（2026-09-01 ~ 2026-09-07）" -ForegroundColor Gray
Write-Host "  安全策略: 已存在 .env 不修改；完整已有数据不覆写，只补缺失日期" -ForegroundColor Gray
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

Write-Step "首次初始化与数据完整性校验完成"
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
