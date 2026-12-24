param(
    [Parameter(Mandatory = $true)][string]$ProjectDir,
    [Parameter(Mandatory = $true)][string]$AgentConfig,
    [string]$PythonExe = "",
    [string]$NssmPath = "nssm",
    [string]$ServiceName = "AutoFluidAgent"
)

$ErrorActionPreference = "Stop"

if (-not $PythonExe) {
    $PythonExe = Join-Path $ProjectDir ".venv\Scripts\python.exe"
}
if (-not (Test-Path $PythonExe)) {
    throw "找不到 Python: $PythonExe（可用 -PythonExe 指定）"
}
if (-not (Test-Path $AgentConfig)) {
    throw "找不到 agent 引导配置: $AgentConfig（参考 autofluid_agent.toml.example）"
}

$nssm = Get-Command $NssmPath -ErrorAction SilentlyContinue
if (-not $nssm) {
    throw "未找到 NSSM。请安装 NSSM 并把 nssm.exe 加入 PATH，或用 -NssmPath 指定完整路径。"
}

$logDir = Split-Path -Parent $AgentConfig
$stdout = Join-Path $logDir "agent.out.log"
$stderr = Join-Path $logDir "agent.err.log"
$args = "-m autofluid agent --config `"$AgentConfig`""

& $nssm.Source install $ServiceName $PythonExe $args
& $nssm.Source set $ServiceName AppDirectory $ProjectDir
& $nssm.Source set $ServiceName AppStdout $stdout
& $nssm.Source set $ServiceName AppStderr $stderr
& $nssm.Source set $ServiceName AppRotateFiles 1
& $nssm.Source set $ServiceName AppRotateBytes 10485760
& $nssm.Source set $ServiceName Start SERVICE_AUTO_START
& $nssm.Source start $ServiceName

Write-Host "已安装并启动服务 $ServiceName"
Write-Host "  配置: $AgentConfig"
Write-Host "  日志: $stdout / $stderr"
Write-Host "提示: token 建议通过系统环境变量 AUTOFLUID_AGENT_TOKEN_<ID> 注入。"
