param(
    [Parameter(Mandatory = $true)][string]$ProjectDir,
    [Parameter(Mandatory = $true)][string]$AgentConfig,
    [string]$PythonExe = "",
    [string]$TaskName = "AutoFluidAgent",
    [string]$User = "$env:USERNAME"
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

$action = New-ScheduledTaskAction `
    -Execute $PythonExe `
    -Argument "-m autofluid agent --config `"$AgentConfig`"" `
    -WorkingDirectory $ProjectDir
$trigger = New-ScheduledTaskTrigger -AtLogOn -User $User
$settings = New-ScheduledTaskSettingsSet `
    -AllowStartIfOnBatteries `
    -DontStopIfGoingOnBatteries `
    -RestartCount 3 `
    -RestartInterval (New-TimeSpan -Minutes 1)

Register-ScheduledTask `
    -TaskName $TaskName `
    -Action $action `
    -Trigger $trigger `
    -Settings $settings `
    -User $User `
    -Force | Out-Null
Start-ScheduledTask -TaskName $TaskName

Write-Host "已注册并在当前用户桌面会话启动计划任务 $TaskName"
Write-Host "说明: SolidWorks/SpaceClaim COM 需要交互式桌面会话，spica 不应作为 Session 0 服务运行。"
Write-Host "  配置: $AgentConfig"
Write-Host "提示: token 建议通过用户/系统环境变量 AUTOFLUID_AGENT_TOKEN_<ID> 注入。"
