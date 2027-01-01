<#
.SYNOPSIS
    EVcharging 首次启动一键初始化脚本（Windows PowerShell 5.1+）。

.DESCRIPTION
    自动完成新 clone 环境所需的一次性准备，并始终确保 MySQL 中具备全部 7 天离线数据：
      1. 挂载/检查原始数据 01-数据
      2. 创建 Python .venv 并安装后端依赖（已有 .venv 保留，仅缺依赖时安装）
      3. 创建并检查 .env（已有 .env 原样保留，不修改；仅新建 .env 时自动处理端口冲突）
      4. 安装前端依赖并生成前端演示缓存（已有 node_modules / tmp/demo 保留）
      5. 下载 Flink Kafka Connector JAR（默认 start.bat 实时链路需要）
      6. 启动 Docker MySQL，执行 bootstrap_db.py（CREATE IF NOT EXISTS，非破坏性）
      7. 校验 MySQL 中 2026-09-01 ~ 2026-09-07 全部 7 天 dws_panel + ADS 完整性；
         只补齐缺失/不完整的日期，完整日期已有数据不覆写；除非显式传入 -Force
      8. 导入/校验预测快照（已有批次不覆盖），完成后提示手动运行 start.bat（本脚本不启动服务）
      9. 可选 -WithHBase：启动 HBase + 导入/校验 7 天街道/网格与区/市投影表
      10. 可选 -WithHive：启动 Hadoop/Hive + HDFS 数据/Tez + Hive ODS→DWD→DWS→ADS 全量校验/导入，
          随后自动执行 Spark JDBC 按日期幂等回写 MySQL 7 张 ads_* 并复核完整性

.EXAMPLE
    .\setup.bat
    默认：初始化/校验全部 7 天数据、下载 Flink JAR、初始化 MySQL；完成后不启动应用，另行运行 start.bat。

.EXAMPLE
    .\setup.bat -RawDataDir "D:\course\01-数据"
    首次运行且尚未挂载 01-数据 时，自动创建 junction 挂载到仓库根目录。

.EXAMPLE
    .\setup.bat -Force
    强制重新灌入全部 7 天离线数据（会删除并重写这些日期的 dws/ADS 分区；不修改 .env）。

.EXAMPLE
    .\setup.bat -WithHBase
    额外启动 HBase 容器、导入/校验 cpw:street_daily / street_15min / grid_latest 以及城市/区县投影（city_15min / city_daily / district_15min / district_daily）全部 7 天数据。

.EXAMPLE
    .\setup.bat -WithHive
    额外启动 Hadoop/Hive 容器、上传/校验 HDFS 7 天 ODS+Tez、导入/校验 Hive ODS/DWD/DWS/ADS/视图，
    并由 Spark JDBC 自动、幂等地回写 MySQL 7 张 ads_*（dws_panel/DIM 仍由 Python ETL 负责）。

.EXAMPLE
    .\setup.bat -WithHBase -WithHive
    同时完成 MySQL + HBase + Hive 全部历史数据初始化与容器状态复查（首次耗时较长）。

.NOTES
    - 默认只初始化 MySQL；HBase 需显式 -WithHBase，Hive 需显式 -WithHive。
    - 可选大数据初始化只补充/校验缺失表，不覆盖已有完整 Hive 表；已有 .env 不修改。
    - 默认不会修改已存在的 .env，也不会在数据完整时重跑 ETL 覆写已有日期数据。
#>
[CmdletBinding()]
param(
    [switch]$Force,
    [switch]$DryRun,
    [switch]$WithHBase,
    [switch]$WithHive,
    [string]$RawDataDir = "",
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
$HBaseTarball = Join-Path $RepoRoot "infra\hbase\hbase-2.6.6-bin.tar.gz"
$HBaseTarballUrl = "https://archive.apache.org/dist/hbase/2.6.6/hbase-2.6.6-bin.tar.gz"
$JdbcHiveJar = Join-Path $RepoRoot "infra\hive\lib\mysql-connector-j-8.4.0.jar"
$JdbcSparkJar = Join-Path $RepoRoot "infra\spark\jars\mysql-connector-j-8.4.0.jar"
$JdbcJarUrl = "https://repo1.maven.org/maven2/com/mysql/mysql-connector-j/8.4.0/mysql-connector-j-8.4.0.jar"
$LfMountFiles = @(
    "infra\hadoop\conf\hadoop-env.sh",
    "infra\hadoop\conf\yarn-env.sh",
    "infra\hadoop\conf\core-site.xml",
    "infra\hadoop\conf\hdfs-site.xml",
    "infra\hadoop\conf\yarn-site.xml",
    "infra\hadoop\conf\mapred-site.xml",
    "infra\hive\conf-cluster\hive-site.xml",
    "infra\hive\conf-cluster\tez-site.xml",
    "infra\scripts\hdfs_upload.sh",
    "infra\hbase\entrypoint.sh",
    "infra\hbase\Dockerfile",
    "infra\hbase\conf\hbase-env.sh",
    "infra\hbase\conf\hbase-site.xml",
    "infra\flink\window.sql",
    "infra\flink\window-compressed.sql",
    "infra\realtime\init_kafka_topics.sh"
)
$HiveExpectedTables = @{
    "cpw_dim" = @("dim_grid", "dim_grid_pile_profile", "dim_pile_info", "dim_slot", "dim_station_info")
    "cpw_ods" = @("ods_pile_15min", "ods_power_15min", "ods_vehicle_15min")
    "cpw_dwd" = @("dwd_pile_long", "dwd_power_15min", "dwd_vehicle_15min", "tri_aligned")
    "cpw_dws" = @("dws_panel")
    "cpw_ads" = @("ads_district_supply", "ads_grid_gap", "ads_grid_heatmap", "ads_kpi", "ads_pile_structure", "ads_quality", "ads_street_daily", "stg_outage", "stg_pile_stats", "stg_power_slot", "stg_power_stats", "stg_vehicle_stats")
    "cpw_app" = @("ads_district_supply", "ads_grid_gap", "ads_grid_heatmap", "ads_kpi", "ads_pile_structure", "ads_quality", "ads_street_daily", "dim_grid", "dim_grid_pile_profile", "dim_pile_info", "dim_station_info", "dws_panel")
}
$HiveExpectedPartitionTables = @(
    "cpw_ods.ods_power_15min", "cpw_ods.ods_vehicle_15min", "cpw_ods.ods_pile_15min",
    "cpw_dwd.dwd_power_15min", "cpw_dwd.dwd_vehicle_15min", "cpw_dwd.dwd_pile_long", "cpw_dwd.tri_aligned",
    "cpw_dws.dws_panel",
    "cpw_ads.stg_power_slot", "cpw_ads.stg_outage", "cpw_ads.stg_power_stats", "cpw_ads.stg_pile_stats", "cpw_ads.stg_vehicle_stats",
    "cpw_ads.ads_kpi", "cpw_ads.ads_district_supply", "cpw_ads.ads_street_daily", "cpw_ads.ads_grid_heatmap",
    "cpw_ads.ads_grid_gap", "cpw_ads.ads_pile_structure", "cpw_ads.ads_quality"
)
$HiveExpectedCounts = [ordered]@{
    "dws_panel" = 3360000
    "ads_kpi" = 7
    "ads_district_supply" = 112
    "ads_street_daily" = 1582
    "ads_grid_heatmap" = 196770
    "ads_grid_gap" = 196770
    "ads_pile_structure" = 28
    "ads_quality" = 112
    "dim_grid" = 28110
}
$HiveAppViews = @(
    "dim_grid", "dim_pile_info", "dim_station_info", "dim_grid_pile_profile",
    "dws_panel", "ads_kpi", "ads_district_supply", "ads_street_daily",
    "ads_grid_heatmap", "ads_grid_gap", "ads_pile_structure", "ads_quality"
)
$script:EnvFileCreated = $false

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
    & $VenvPython -B -c "import fastapi, uvicorn, pymysql, sqlglot, openai, confluent_kafka, pyhive, happybase, thrift, pandas, numpy, pytest" *> $null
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
        $script:EnvFileCreated = $true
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
function Update-StoreCoverage([string]$Source, [string]$State = "", [string]$SparkBatch = "") {
    $verifyArgs = @("-B", "scripts\verify_data_coverage.py", $Source)
    if ($State) { $verifyArgs += @("--state", $State) }
    if ($SparkBatch) { $verifyArgs += @("--spark-batch", $SparkBatch) }
    Invoke-Checked -Exe $VenvPython -Arguments $verifyArgs -Label "更新 $Source 装载范围"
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
        Update-StoreCoverage mysql loading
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
            Update-StoreCoverage mysql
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
function Get-ContainerState {
    param([string]$Name)
    $cap = Invoke-Capture -Exe "docker" -Arguments @(
        "inspect", "--format", "{{.State.Status}}|{{if .State.Health}}{{.State.Health.Status}}{{else}}none{{end}}", $Name
    )
    if ($cap.ExitCode -ne 0) { return "missing" }
    return $cap.Output.Trim()
}
function Enable-OptionalEnvFlag {
    param([string]$Key)
    $value = Get-DotEnvValue -Path $EnvFile -Key $Key -Default "false"
    if ($value -eq "true") {
        Write-Ok ".env 已启用 $Key=true"
        return
    }
    if ($script:EnvFileCreated) {
        Set-DotEnvValue -Path $EnvFile -Key $Key -Value "true"
        Write-Ok "新建 .env 已设置 $Key=true"
    } else {
        Write-WarnMsg "已有 .env 中 $Key=$value（脚本不修改已有 .env）；请手动改为 $Key=true 后重启后端以启用该数据源"
    }
}
function Ensure-LfFiles {
    param([string[]]$RelativePaths)
    $changed = @()
    $utf8 = New-Object System.Text.UTF8Encoding($false)
    foreach ($rel in $RelativePaths) {
        $path = Join-Path $RepoRoot $rel
        if (-not (Test-Path -LiteralPath $path)) { continue }
        $bytes = [System.IO.File]::ReadAllBytes($path)
        $hasBom = ($bytes.Length -ge 3 -and $bytes[0] -eq 0xEF -and $bytes[1] -eq 0xBB -and $bytes[2] -eq 0xBF)
        $text = [System.Text.Encoding]::UTF8.GetString($bytes)
        if ($hasBom) { $text = $text.Substring(1) }
        $normalized = $text.Replace("`r`n", "`n").Replace("`r", "`n")
        if ($hasBom -or $normalized -ne $text) {
            [System.IO.File]::WriteAllText($path, $normalized, $utf8)
            $changed += $rel
        }
    }
    if ($changed.Count -gt 0) {
        Write-Ok ("已将容器挂载配置统一为 LF 行尾：" + ($changed -join ", "))
    }
}
function Get-HBaseCounts {
    $probe = @'
import json, sys
sys.path.insert(0, 'backend')
from app.agents.query.access_paths import hbase_required_metadata_columns
from app.config import get_settings
import happybase
s = get_settings()
conn = happybase.Connection(s.hbase_thrift_host, port=int(s.hbase_thrift_port), timeout=30000)
conn.open()
try:
    tables = sorted(t.decode() for t in conn.tables())
    out = {'tables': tables, 'metadata_ok': {}}
    required = hbase_required_metadata_columns()
    for key in ('street_daily', 'street_15min', 'grid_latest',
                'city_15min', 'city_daily', 'district_15min', 'district_daily'):
        name = s.hbase_namespace + ':' + key
        out[key] = sum(1 for _ in conn.table(name).scan()) if name in tables else -1
        columns = required.get(key) or ()
        if columns and name in tables:
            encoded = [('d:' + column).encode() for column in columns]
            found = set()
            for _, cells in conn.table(name).scan(columns=encoded, limit=200):
                found.update(col.split(b':', 1)[1].decode() for col in cells)
                if set(columns) <= found:
                    break
            out['metadata_ok'][key] = set(columns) <= found
    print(json.dumps(out))
finally:
    conn.close()
'@
    $capture = Invoke-Capture -Exe $VenvPython -Arguments @("-B", "-c", $probe)
    if ($capture.ExitCode -ne 0) {
        throw "读取 HBase 数据失败：$($capture.Output.Trim())"
    }
    return ($capture.Output | ConvertFrom-Json)
}
function Get-HBaseProblems {
    param($Counts)
    $expected = [ordered]@{
        "street_daily" = 1582; "street_15min" = 151872; "grid_latest" = 28110
        "city_15min" = 672; "city_daily" = 7; "district_15min" = 10752; "district_daily" = 112
    }
    $problems = New-Object System.Collections.Generic.List[string]
    foreach ($k in $expected.Keys) {
        $value = 0
        $prop = $Counts.PSObject.Properties[$k]
        if ($null -ne $prop -and $null -ne $prop.Value) { $value = [int64]$prop.Value }
        if ($value -lt [int64]$expected[$k]) {
            $problems.Add("$k=$value（期望 >= $($expected[$k])）")
        }
    }
    $metadataOk = $Counts.PSObject.Properties['metadata_ok']
    if ($null -ne $metadataOk -and $null -ne $metadataOk.Value) {
        foreach ($p in $metadataOk.Value.PSObject.Properties) {
            if (-not [bool]$p.Value) {
                $countProp = $Counts.PSObject.Properties[$p.Name]
                $value = if ($null -ne $countProp -and $null -ne $countProp.Value) { [int64]$countProp.Value } else { 0 }
                if ($value -gt 0) {
                    $problems.Add("$($p.Name) 缺少访问路径要求的覆盖元数据列")
                }
            }
        }
    }
    return @($problems)
}
function Ensure-HBase {
    Write-Step "HBase 2.6.6 初始化与数据校验（-WithHBase）"
    Update-StoreCoverage hbase loading
    Ensure-LfFiles -RelativePaths @(
        "infra\hbase\entrypoint.sh",
        "infra\hbase\Dockerfile",
        "infra\hbase\conf\hbase-env.sh",
        "infra\hbase\conf\hbase-site.xml"
    )
    $tarballOk = (Test-Path -LiteralPath $HBaseTarball) -and ((Get-Item -LiteralPath $HBaseTarball).Length -gt 100MB)
    if (-not $tarballOk) {
        $curl = Get-Command curl.exe -ErrorAction SilentlyContinue
        if (-not $curl) {
            throw "缺少 infra\hbase\hbase-2.6.6-bin.tar.gz 且未找到 curl.exe；请手动下载 HBase 2.6.6 tarball 到 $HBaseTarball"
        }
        New-Item -ItemType Directory -Force -Path (Split-Path -Parent $HBaseTarball) | Out-Null
        Remove-Item -LiteralPath $HBaseTarball -Force -ErrorAction SilentlyContinue
        Invoke-Checked -Exe $curl.Source -Arguments @("--ssl-no-revoke", "-L", "--fail", "-o", $HBaseTarball, $HBaseTarballUrl) -Label "下载 HBase 2.6.6 官方 tarball（约 342MB）"
        if (-not (Test-Path -LiteralPath $HBaseTarball) -or ((Get-Item -LiteralPath $HBaseTarball).Length -le 100MB)) {
            throw "HBase tarball 下载失败或文件过小：$HBaseTarball"
        }
    }
    Invoke-Checked -Exe "docker" -Arguments @("compose", "--profile", "hbase", "up", "-d", "--build", "hbase") -Label "构建并启动 evcharging-hbase"
    $restartedHBase = $false
    $healthy = $false
    for ($i = 0; $i -lt 120; $i++) {
        $state = Get-ContainerState "evcharging-hbase"
        if ($state -eq "running|healthy") { $healthy = $true; break }
        if ($state -eq "running|unhealthy" -and -not $restartedHBase) {
            Write-WarnMsg "evcharging-hbase 运行但 HMaster/MiniZK 未就绪，重启容器后重试..."
            Invoke-Checked -Exe "docker" -Arguments @("compose", "--profile", "hbase", "restart", "hbase") -Label "重启 evcharging-hbase"
            $restartedHBase = $true
        }
        Start-Sleep -Seconds 2
    }
    if (-not $healthy) {
        throw "等待 evcharging-hbase healthy 超时（当前状态：$(Get-ContainerState 'evcharging-hbase')）；请查看 docker logs --tail 50 evcharging-hbase"
    }
    Write-Ok "evcharging-hbase 正在运行且 healthy"

    try {
        $counts = Get-HBaseCounts
    } catch {
        if ($restartedHBase) { throw }
        Write-WarnMsg "HBase master/ZooKeeper 未响应，重启容器后重试一次..."
        Invoke-Checked -Exe "docker" -Arguments @("compose", "--profile", "hbase", "restart", "hbase") -Label "重启 evcharging-hbase"
        $restartedHBase = $true
        $healthy = $false
        for ($i = 0; $i -lt 120; $i++) {
            $state = Get-ContainerState "evcharging-hbase"
            if ($state -eq "running|healthy") { $healthy = $true; break }
            Start-Sleep -Seconds 2
        }
        if (-not $healthy) { throw }
        $counts = Get-HBaseCounts
    }
    $problems = Get-HBaseProblems -Counts $counts
    if ($problems.Count -gt 0) {
        Write-Step "HBase 数据不完整，执行 infra\etl\load_hbase.py 灌入全部 7 天数据"
        Invoke-Checked -Exe $VenvPython -Arguments @("-B", "infra\etl\load_hbase.py") -Label "load_hbase.py（MySQL ADS/dws → HBase 服务表与区/市投影）"
        $counts = Get-HBaseCounts
        $problems = Get-HBaseProblems -Counts $counts
        if ($problems.Count -gt 0) {
            throw "HBase 灌数后仍不完整：$($problems -join '; ')"
        }
    } else {
        Write-Ok "HBase 已包含完整 7 天数据，跳过重灌"
        Update-StoreCoverage hbase
    }
    Write-Ok "HBase 行数校验通过：street_daily=$($counts.street_daily), street_15min=$($counts.street_15min), grid_latest=$($counts.grid_latest), city_15min=$($counts.city_15min), city_daily=$($counts.city_daily), district_15min=$($counts.district_15min), district_daily=$($counts.district_daily)"
    Enable-OptionalEnvFlag "HBASE_ENABLED"
}
function Ensure-JdbcJars {
    $needHive = (-not (Test-Path -LiteralPath $JdbcHiveJar)) -or ((Get-Item -LiteralPath $JdbcHiveJar).Length -lt 500000)
    if ($needHive) {
        $curl = Get-Command curl.exe -ErrorAction SilentlyContinue
        if (-not $curl) {
            throw "缺少 $JdbcHiveJar 且未找到 curl.exe；请手动下载 MySQL JDBC 8.4.0 到该路径"
        }
        New-Item -ItemType Directory -Force -Path (Split-Path -Parent $JdbcHiveJar) | Out-Null
        Remove-Item -LiteralPath $JdbcHiveJar -Force -ErrorAction SilentlyContinue
        Invoke-Checked -Exe $curl.Source -Arguments @("--ssl-no-revoke", "-L", "--fail", "-o", $JdbcHiveJar, $JdbcJarUrl) -Label "下载 MySQL JDBC 驱动（Hive）"
        if (-not (Test-Path -LiteralPath $JdbcHiveJar) -or ((Get-Item -LiteralPath $JdbcHiveJar).Length -lt 500000)) {
            throw "MySQL JDBC 驱动下载失败：$JdbcHiveJar"
        }
    }
    $needSpark = (-not (Test-Path -LiteralPath $JdbcSparkJar)) -or ((Get-Item -LiteralPath $JdbcSparkJar).Length -lt 500000)
    if ($needSpark) {
        New-Item -ItemType Directory -Force -Path (Split-Path -Parent $JdbcSparkJar) | Out-Null
        Copy-Item -LiteralPath $JdbcHiveJar -Destination $JdbcSparkJar -Force
    }
    Write-Ok "MySQL JDBC 驱动已就绪（infra\hive\lib 与 infra\spark\jars）"
}
function Test-HdfsPath {
    param([string]$Path)
    $cap = Invoke-Capture -Exe "docker" -Arguments @("exec", "evcharging-namenode", "hdfs", "dfs", "-test", "-e", $Path)
    return $cap.ExitCode -eq 0
}
function Wait-HiveContainers {
    $required = @(
        "evcharging-namenode", "evcharging-datanode", "evcharging-resourcemanager", "evcharging-nodemanager",
        "evcharging-hive-metastore", "evcharging-hive"
    )
    $needHealthy = @(
        "evcharging-namenode", "evcharging-datanode", "evcharging-resourcemanager",
        "evcharging-hive-metastore", "evcharging-hive"
    )
    for ($i = 0; $i -lt 180; $i++) {
        $ready = $true
        foreach ($name in $required) {
            $state = Get-ContainerState $name
            $parts = $state -split '\|'
            $status = $parts[0]
            $health = if ($parts.Length -gt 1) { $parts[1] } else { "none" }
            if ($status -ne "running") { $ready = $false; break }
            if (($needHealthy -contains $name) -and ($health -ne "healthy")) { $ready = $false; break }
        }
        if ($ready) { return }
        Start-Sleep -Seconds 2
    }
    $summary = @()
    foreach ($name in $required) { $summary += "$name=$(Get-ContainerState $name)" }
    throw "等待 Hadoop/Hive 容器就绪超时（$($summary -join ', ')）；请检查 docker compose --profile hive logs"
}
function Get-HiveProbe {
    $probe = @'
import json, sys
sys.path.insert(0, 'backend')
from app.config import get_settings
from pyhive import hive
s = get_settings()
conn = hive.Connection(host=s.hive_host, port=int(s.hive_port), username='root', database='default', auth='NOSASL')
try:
    cur = conn.cursor()
    out = {'tables': {}, 'parts': {}, 'counts': {}}
    cur.execute('SHOW DATABASES')
    dbs = set(r[0] for r in cur.fetchall())
    for db in ['cpw_dim', 'cpw_ods', 'cpw_dwd', 'cpw_dws', 'cpw_ads', 'cpw_app']:
        if db in dbs:
            cur.execute(f'SHOW TABLES IN {db}')
            out['tables'][db] = sorted(r[0] for r in cur.fetchall())
        else:
            out['tables'][db] = []
    parts_tables = [
        'cpw_ods.ods_power_15min', 'cpw_ods.ods_vehicle_15min', 'cpw_ods.ods_pile_15min',
        'cpw_dwd.dwd_power_15min', 'cpw_dwd.dwd_vehicle_15min', 'cpw_dwd.dwd_pile_long', 'cpw_dwd.tri_aligned',
        'cpw_dws.dws_panel',
        'cpw_ads.stg_power_slot', 'cpw_ads.stg_outage', 'cpw_ads.stg_power_stats', 'cpw_ads.stg_pile_stats', 'cpw_ads.stg_vehicle_stats',
        'cpw_ads.ads_kpi', 'cpw_ads.ads_district_supply', 'cpw_ads.ads_street_daily', 'cpw_ads.ads_grid_heatmap',
        'cpw_ads.ads_grid_gap', 'cpw_ads.ads_pile_structure', 'cpw_ads.ads_quality',
    ]
    for full in parts_tables:
        db, table = full.split('.', 1)
        if db in dbs and table in out['tables'].get(db, []):
            cur.execute(f'SHOW PARTITIONS {full}')
            out['parts'][full] = sorted(r[0] for r in cur.fetchall())
        else:
            out['parts'][full] = []
    needed = [
        ('cpw_app', 'dws_panel'), ('cpw_app', 'ads_kpi'), ('cpw_app', 'ads_district_supply'),
        ('cpw_app', 'ads_street_daily'), ('cpw_app', 'ads_grid_heatmap'), ('cpw_app', 'ads_grid_gap'),
        ('cpw_app', 'ads_pile_structure'), ('cpw_app', 'ads_quality'), ('cpw_dim', 'dim_grid'),
    ]
    if all(table in out['tables'].get(db, []) for db, table in needed):
        sql = (
            '''SELECT 'dws_panel' AS t, COUNT(*) AS n FROM cpw_app.dws_panel '''
            '''UNION ALL SELECT 'ads_kpi', COUNT(*) FROM cpw_app.ads_kpi '''
            '''UNION ALL SELECT 'ads_district_supply', COUNT(*) FROM cpw_app.ads_district_supply '''
            '''UNION ALL SELECT 'ads_street_daily', COUNT(*) FROM cpw_app.ads_street_daily '''
            '''UNION ALL SELECT 'ads_grid_heatmap', COUNT(*) FROM cpw_app.ads_grid_heatmap '''
            '''UNION ALL SELECT 'ads_grid_gap', COUNT(*) FROM cpw_app.ads_grid_gap '''
            '''UNION ALL SELECT 'ads_pile_structure', COUNT(*) FROM cpw_app.ads_pile_structure '''
            '''UNION ALL SELECT 'ads_quality', COUNT(*) FROM cpw_app.ads_quality '''
            '''UNION ALL SELECT 'dim_grid', COUNT(*) FROM cpw_dim.dim_grid'''
        )
        cur.execute(sql)
        out['counts'] = {str(r[0]): int(r[1]) for r in cur.fetchall()}
    print(json.dumps(out))
finally:
    conn.close()
'@
    $capture = Invoke-Capture -Exe $VenvPython -Arguments @("-B", "-c", $probe)
    if ($capture.ExitCode -ne 0) {
        throw "查询 Hive 数据完整性失败：$($capture.Output.Trim())"
    }
    return ($capture.Output | ConvertFrom-Json)
}
function Get-HiveProblems {
    param($Probe)
    $problems = New-Object System.Collections.Generic.List[string]
    foreach ($db in $HiveExpectedTables.Keys) {
        $actual = @()
        $dbProp = $Probe.tables.PSObject.Properties[$db]
        if ($null -ne $dbProp -and $null -ne $dbProp.Value) { $actual = @($dbProp.Value) }
        foreach ($table in $HiveExpectedTables[$db]) {
            if ($actual -notcontains $table) { $problems.Add("缺少表 $db.$table") }
        }
    }
    $expectedParts = @()
    foreach ($d in $ExpectedDates) { $expectedParts += "dt=$($d.Replace('-', ''))" }
    foreach ($full in $HiveExpectedPartitionTables) {
        $actualParts = @()
        $partProp = $Probe.parts.PSObject.Properties[$full]
        if ($null -ne $partProp -and $null -ne $partProp.Value) { $actualParts = @($partProp.Value) }
        foreach ($p in $expectedParts) {
            if ($actualParts -notcontains $p) { $problems.Add("分区缺失 $full/$p") }
        }
    }
    foreach ($key in $HiveExpectedCounts.Keys) {
        $count = 0
        $countProp = $Probe.counts.PSObject.Properties[$key]
        if ($null -ne $countProp -and $null -ne $countProp.Value) { $count = [int64]$countProp.Value }
        if ($count -lt [int64]$HiveExpectedCounts[$key]) {
            $problems.Add("行数不足 $key=$count（期望 >= $($HiveExpectedCounts[$key])）")
        }
    }
    return @($problems)
}
function Invoke-SparkAdsSync {
    Write-Step "Spark JDBC 回写 Hive ADS → MySQL cpw_app.ads_*（按日期幂等）"
    $upstream = (Get-Content -Raw -Encoding UTF8 -LiteralPath (Join-Path $TmpDir "data_coverage\hive.json") | ConvertFrom-Json).batch
    Update-StoreCoverage mysql loading
    try {
        Invoke-Checked -Exe "docker" -Arguments @(
            "compose", "--profile", "spark", "run", "--rm", "--no-deps", "spark",
            "/opt/spark/bin/spark-submit", "--master", "local[2]", "--driver-memory", "1g",
            "--jars", "/spark-sync/jars/mysql-connector-j-8.4.0.jar",
            "/spark-sync/sync_hive_to_mysql.py"
        ) -Label "Spark JDBC 回写 Hive ADS 到 MySQL（自动）"
        $sparkCoverage = Get-DataCoverage
        $sparkMissing = Get-MissingDates -Coverage $sparkCoverage
        if ($sparkMissing.Count -gt 0) {
            throw "Spark JDBC 回写后 MySQL ADS 数据不完整，缺失/不完整日期：$($sparkMissing -join ', ')"
        }
    } catch {
        Update-StoreCoverage mysql failed
        throw
    }
    Update-StoreCoverage mysql -SparkBatch $upstream
    Write-Ok "Spark JDBC 回写完成，MySQL 7 天 ADS 完整性复核通过"
}
function Ensure-Hive {
    Write-Step "Hadoop + Hive on Tez 初始化与数据校验（-WithHive）"
    Update-StoreCoverage hive loading
    Ensure-LfFiles -RelativePaths $LfMountFiles
    Ensure-JdbcJars
    $hiveSite = Join-Path $RepoRoot "infra\hive\conf-cluster\hive-site.xml"
    $siteText = [System.IO.File]::ReadAllText($hiveSite, [System.Text.Encoding]::UTF8)
    $sitePassword = ""
    if ($siteText -match '(?s)<name>\s*javax\.jdo\.option\.ConnectionPassword\s*</name>\s*<value>\s*(.*?)\s*</value>') {
        $sitePassword = $matches[1].Trim()
    }
    $envRootPassword = Get-DotEnvValue -Path $EnvFile -Key "MYSQL_ROOT_PASSWORD" -Default "change_me_dev"
    if ($sitePassword -and $envRootPassword -ne $sitePassword) {
        throw ".env 的 MYSQL_ROOT_PASSWORD 与 infra\hive\conf-cluster\hive-site.xml 的 javax.jdo.option.ConnectionPassword 不一致，Hive Metastore 无法连接 MySQL；请将两者设为一致后重试（脚本不会修改已有 .env/配置）。"
    }
    $hadoopImg = Invoke-Capture -Exe "docker" -Arguments @("image", "inspect", "evcharging-hadoop:3.4.1-java17")
    if ($hadoopImg.ExitCode -ne 0) {
        Invoke-Checked -Exe "docker" -Arguments @("compose", "--profile", "hadoop", "build") -Label "构建 evcharging-hadoop:3.4.1-java17 镜像"
    }
    Invoke-Checked -Exe "docker" -Arguments @("compose", "--profile", "hive", "up", "-d") -Label "启动 Hadoop + Hive 容器（--profile hive）"
    Start-Sleep -Seconds 3
    $hiveState = Get-ContainerState "evcharging-hive"
    if (-not $hiveState.StartsWith("running")) {
        Write-WarnMsg "evcharging-hive 未正常启动（$hiveState），强制重建该容器..."
        Invoke-Checked -Exe "docker" -Arguments @("compose", "--profile", "hive", "up", "-d", "--no-deps", "--force-recreate", "hive") -Label "重建 evcharging-hive"
    }
    Wait-HiveContainers
    Write-Ok "evcharging-namenode/datanode/resourcemanager/nodemanager/hive-metastore/hive 均已运行"

    $networkCap = Invoke-Capture -Exe "docker" -Arguments @("inspect", "--format", "{{range `$k,`$v := .NetworkSettings.Networks}}{{`$k}}{{end}}", "evcharging-namenode")
    if ($networkCap.ExitCode -ne 0 -or -not $networkCap.Output.Trim()) {
        throw "无法获取 evcharging-namenode 所在 Docker 网络名称"
    }
    $dockerNetwork = $networkCap.Output.Trim()
    $repoPosix = $RepoRoot.Replace("\", "/")
    $rawPosix = $RawDir.Replace("\", "/")

    $missingHdfs = New-Object System.Collections.Generic.List[string]
    foreach ($f in @("sh_grid_500m", "pile_info", "station_info", "grid_pile_profile")) {
        if (-not (Test-HdfsPath "/cpw/dim/$f/$f.csv")) { $missingHdfs.Add("dim/$f") }
    }
    foreach ($dateIso in $ExpectedDates) {
        $dt = $dateIso.Replace("-", "")
        foreach ($pair in @(@("power", "power_15min.csv"), @("pile", "charge_15min.csv"), @("vehicle", "vehicle_15min.csv"))) {
            $dom = $pair[0]
            $fname = $pair[1]
            if (-not (Test-HdfsPath "/cpw/ods/$dom/dt=$dt/$fname")) {
                $missingHdfs.Add("ods/$dom@dt=$dt")
            }
        }
    }
    if ($missingHdfs.Count -gt 0) {
        Write-Step "HDFS 缺少 $($missingHdfs.Count) 项历史数据，上传 01-数据 到 HDFS（约 3.4GB，耗时数分钟）"
        Invoke-Checked -Exe "docker" -Arguments @(
            "run", "--rm", "--network", $dockerNetwork, "--user", "0:0", "--entrypoint", "bash",
            "-v", "${repoPosix}/infra/hadoop/conf:/conf:ro",
            "-v", "${rawPosix}:/data:ro",
            "-v", "${repoPosix}/infra/scripts:/scripts:ro",
            "evcharging-hadoop:3.4.1-java17", "/scripts/hdfs_upload.sh"
        ) -Label "hdfs_upload.sh 上传 DIM + 7 天 ODS"
    } else {
        Write-Ok "HDFS 已包含完整 DIM + 7 天 ODS 历史数据"
    }
    $needTez = -not (Test-HdfsPath "/cpw/tez/tez-0.10.5/tez-dag-0.10.5.jar")
    if ($needTez) {
        Write-Step "上传 Tez 0.10.5 到 HDFS（使用 apache/hive:4.1.0 镜像内置 /opt/tez）"
        $tezCmd = 'export HADOOP_CONF_DIR=/conf; export PATH=/opt/hadoop/bin:$PATH; hdfs dfs -mkdir -p /cpw/tez/tez-0.10.5/lib; hdfs dfs -put -f /opt/tez/*.jar /cpw/tez/tez-0.10.5/; hdfs dfs -put -f /opt/tez/lib/*.jar /cpw/tez/tez-0.10.5/lib/; hdfs dfs -chmod -R 777 /cpw/tez'
        Invoke-Checked -Exe "docker" -Arguments @(
            "run", "--rm", "--network", $dockerNetwork,
            "-v", "${repoPosix}/infra/hadoop/conf:/conf:ro",
            "--entrypoint", "bash", "apache/hive:4.1.0", "-c", $tezCmd
        ) -Label "上传 Tez 0.10.5 jars 到 HDFS"
    } else {
        Write-Ok "HDFS 已包含 Tez 0.10.5"
    }
    $stillMissingHdfs = New-Object System.Collections.Generic.List[string]
    foreach ($dateIso in $ExpectedDates) {
        $dt = $dateIso.Replace("-", "")
        foreach ($pair in @(@("power", "power_15min.csv"), @("pile", "charge_15min.csv"), @("vehicle", "vehicle_15min.csv"))) {
            if (-not (Test-HdfsPath "/cpw/ods/$($pair[0])/dt=$dt/$($pair[1])")) { $stillMissingHdfs.Add("$($pair[0])/dt=$dt") }
        }
    }
    if (-not (Test-HdfsPath "/cpw/tez/tez-0.10.5/tez-dag-0.10.5.jar")) { $stillMissingHdfs.Add("tez") }
    if ($stillMissingHdfs.Count -gt 0) {
        throw "HDFS 数据校验失败，仍缺少：$($stillMissingHdfs -join ', ')"
    }
    Write-Ok "HDFS 7 天 ODS + DIM + Tez 校验通过"

    $probe = Get-HiveProbe
    $problems = Get-HiveProblems -Probe $probe
    if ($problems.Count -gt 0) {
        Write-Step "Hive 数据不完整，执行 ODS→DWD→DWS→ADS→视图 全量初始化（首次耗时约 15 分钟，请耐心等待）"
        foreach ($file in @("03_ods_hdfs.sql", "04_dwd.sql", "05_dws.sql", "06_ads.sql")) {
            Invoke-Checked -Exe $VenvPython -Arguments @("-B", "infra\etl\hive_bootstrap.py", "--files", $file) -Label "hive_bootstrap.py --files $file"
        }
        foreach ($view in $HiveAppViews) {
            Invoke-Checked -Exe $VenvPython -Arguments @("-B", "infra\etl\hive_bootstrap.py", "--query", "DROP VIEW IF EXISTS cpw_app.$view") -Label "DROP VIEW IF EXISTS cpw_app.$view"
        }
        Invoke-Checked -Exe $VenvPython -Arguments @("-B", "infra\etl\hive_bootstrap.py", "--files", "07_cpw_app_views.sql") -Label "hive_bootstrap.py --files 07_cpw_app_views.sql"
        $probe = Get-HiveProbe
        $problems = Get-HiveProblems -Probe $probe
        if ($problems.Count -gt 0) {
            throw "Hive 初始化后校验仍失败：$($problems -join '; ')"
        }
    } else {
        Write-Ok "Hive 已包含完整 7 天 ODS/DWD/DWS/ADS 与 cpw_app 视图，跳过重算"
        Update-StoreCoverage hive
    }
    Write-Ok "Hive 数据校验通过：6 个库表齐全、20 张分区表各 7 天、dws_panel=$($probe.counts.dws_panel) 行"
    Invoke-SparkAdsSync
    Enable-OptionalEnvFlag "HIVE_ENABLED"
}


if ($DryRun) {
    Write-Host "[DryRun] 首次初始化脚本将执行（只准备环境与数据，不启动后端/前端）：" -ForegroundColor Cyan
    Write-Host "  1) 检查/挂载 01-数据（4 DIM + 7 天 ODS 完整，可传 -RawDataDir）"
    Write-Host "  2) 创建/检查 .venv 与后端依赖（保留已有 .venv）"
    Write-Host "  3) 缺失时才创建 .env；已有 .env 原样保留（仅在新建 .env 时自动处理端口冲突）"
    Write-Host "  4) npm ci + 生成 frontend\tmp\demo 演示缓存（保留完整已有缓存）"
    Write-Host "  5) 下载 Flink Kafka Connector JAR（默认 start.bat 实时链路需要；已有则保留）"
    Write-Host "  6) docker compose up -d mysql + bootstrap_db.py（非破坏性）"
    Write-Host "  7) 校验全部 7 天（2026-09-01 ~ 2026-09-07）dws_panel + 7 ADS + 4 DIM 完整性；只补齐缺失日期，不覆写完整日期；-Force 才全量重灌"
    Write-Host "  8) 导入/校验预测快照（已有批次不覆盖）"
    if ($WithHBase) {
        Write-Host "  9) -WithHBase：检查/下载 HBase tarball，启动 evcharging-hbase，校验/灌入街道/网格与区/市投影表并确认容器 healthy"
    }
    if ($WithHive) {
        Write-Host "  9) -WithHive：检查 JDBC 驱动，启动 Hadoop/Hive 容器，校验/上传 HDFS 7 天 ODS + DIM + Tez，校验/构建 Hive ODS→DWD→DWS→ADS→视图，并由 Spark JDBC 自动幂等回写 MySQL 7 张 ads_* 后复核完整性"
    }
    Write-Host "  10) 完成后检查数据容器状态并打印后续启动命令，不自动调用 start.ps1"
    Write-Host "  RepoRoot=$RepoRoot  Force=$Force  WithHBase=$WithHBase  WithHive=$WithHive"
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
Ensure-FlinkJar
Ensure-MySQLAndData -MysqlPort $mysqlPort

if ($WithHBase) {
    Ensure-HBase
}
if ($WithHive) {
    Ensure-Hive
}

if ($WithHBase -or $WithHive) {
    Write-Step "启动其余项目容器（Kafka/Flink 实时栈 + Spark）"
    Invoke-Checked -Exe "docker" -Arguments @("compose", "--profile", "realtime", "--profile", "spark", "up", "-d") -Label "启动 Kafka/Flink 实时栈与 Spark 容器"
    $brokerHealthy = $false
    for ($i = 0; $i -lt 45; $i++) {
        if ((Get-ContainerState "evcharging-broker") -eq "running|healthy") { $brokerHealthy = $true; break }
        Start-Sleep -Seconds 2
    }
    if (-not $brokerHealthy) {
        throw "等待 evcharging-broker healthy 超时（当前状态：$(Get-ContainerState 'evcharging-broker')）"
    }
    Start-Sleep -Seconds 3
    Write-Step "项目全部容器运行状态复查"
    $requiredContainers = @(
        "evcharging-mysql", "evcharging-broker", "evcharging-jobmanager", "evcharging-taskmanager", "evcharging-spark"
    )
    if ($WithHBase) { $requiredContainers += "evcharging-hbase" }
    if ($WithHive) {
        $requiredContainers += @(
            "evcharging-namenode", "evcharging-datanode", "evcharging-resourcemanager", "evcharging-nodemanager",
            "evcharging-hive-metastore", "evcharging-hive"
        )
    }
    foreach ($containerName in $requiredContainers) {
        $state = Get-ContainerState $containerName
        Write-Host "  $containerName : $state"
        if (-not $state.StartsWith("running")) {
            throw "容器 $containerName 未正常运行：$state"
        }
    }
    Write-Ok "项目常驻容器全部运行中（evcharging-kafka-init-1 为一次性初始化任务，退出码 0 属正常）"
}

Write-Step "首次初始化与数据完整性校验完成"
Write-Ok "setup 不会自动启动应用；请接下来手动启动："
Write-Host "  默认完整实时链路（真实 1x，全天约 24h）：.\start.bat" -ForegroundColor Green
Write-Host "  快速演示启动（压缩回放，全天约 16 分钟，约 1 分钟出首窗）：.\start.bat -RealtimeSlotSeconds 10" -ForegroundColor Green
Write-Host "  仅 MySQL + 前后端：.\start.bat -NoRealtime" -ForegroundColor DarkGray
Write-Host "  指定页面：.\start.bat -NoRealtime -Page history（页面可选 chat/history/realtime/forecast）" -ForegroundColor DarkGray
