# ============================================================
# 每日音量计划任务 - 管理员一次性安装脚本（可选）
# 用法：以管理员身份打开 PowerShell 后运行本脚本
# 作用：保留 08:00 / 18:00 定时任务，新增「登录时 / 睡眠唤醒时」自愈任务，
#       所有触发均为一次性执行、检查完即退出（无常驻守护进程）
# 日志：C:\Users\fox\Scripts\volume_schedule.log
# ============================================================

$ErrorActionPreference = 'Stop'
$py = 'D:\program\anaconda\pythonw.exe'
$script = 'C:\Users\fox\Scripts\volume_schedule.py'
$backupXml = Join-Path $PSScriptRoot 'volume_mute_task_backup_20261225.xml'

if (-not ([Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()).IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) {
    Write-Host '请以管理员身份运行此脚本！' -ForegroundColor Red
    exit 1
}

# 1) 给 08:00 定时任务开启「错过后尽快启动」与「唤醒运行」（若备份可用则从备份构建）
if (Test-Path $backupXml) {
    $xml = [System.IO.File]::ReadAllText($backupXml).TrimStart([char]0xFEFF)
} else {
    $xml = Export-ScheduledTask -TaskName '音量-每日0800静音'
}
if ($xml -notmatch '<StartWhenAvailable>') {
    $xml = $xml.Replace('</Settings>', '  <StartWhenAvailable>true</StartWhenAvailable>' + "`n" + '    </Settings>')
}
if ($xml -notmatch '<WakeToRun>') {
    $xml = $xml.Replace('</Settings>', '  <WakeToRun>true</WakeToRun>' + "`n" + '    </Settings>')
}
Register-ScheduledTask -TaskName '音量-每日0800静音' -Xml $xml -Force | Out-Null

# 2) 新建登录 / 唤醒一次性自愈任务（白天静音自愈，弹窗恢复仍由 18:00 任务负责）
$wakeSub = '*[System[Provider[@Name="Microsoft-Windows-Kernel-Power"] and EventID=107]]'
$loginTaskXml = @"
<?xml version="1.0" encoding="UTF-16"?>
<Task version="1.2" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">
  <RegistrationInfo>
    <Description>登录及睡眠唤醒后按实际静音状态自愈；08:00-17:59 补静音，检查完即退出；日志见 volume_schedule.log</Description>
  </RegistrationInfo>
  <Triggers>
    <SessionStateChangeTrigger>
      <Enabled>true</Enabled>
      <StateChange>SessionUnlock</StateChange>
      <UserId>$([Security.Principal.WindowsIdentity]::GetCurrent().User.Value)</UserId>
    </SessionStateChangeTrigger>
    <EventTrigger>
      <Enabled>true</Enabled>
      <Subscription>&lt;QueryList&gt;&lt;Query Id="0" Path="System"&gt;&lt;Select Path="System"&gt;$wakeSub&lt;/Select&gt;&lt;/Query&gt;&lt;/QueryList&gt;</Subscription>
    </EventTrigger>
    <LogonTrigger><Enabled>true</Enabled></LogonTrigger>
  </Triggers>
  <Principals>
    <Principal id="Author">
      <UserId>$([Security.Principal.WindowsIdentity]::GetCurrent().Name)</UserId>
      <LogonType>InteractiveToken</LogonType>
      <RunLevel>LeastPrivilege</RunLevel>
    </Principal>
  </Principals>
  <Settings>
    <MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy>
    <DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>
    <StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>
    <AllowHardTerminate>true</AllowHardTerminate>
    <StartWhenAvailable>true</StartWhenAvailable>
    <RunOnlyIfNetworkAvailable>false</RunOnlyIfNetworkAvailable>
    <IdleSettings><StopOnIdleEnd>false</StopOnIdleEnd><RestartOnIdle>false</RestartOnIdle></IdleSettings>
    <AllowStartOnDemand>true</AllowStartOnDemand>
    <Enabled>true</Enabled>
    <Hidden>false</Hidden>
    <RunOnlyIfIdle>false</RunOnlyIfIdle>
    <WakeToRun>false</WakeToRun>
    <ExecutionTimeLimit>PT10M</ExecutionTimeLimit>
    <Priority>7</Priority>
  </Settings>
  <Actions Context="Author">
    <Exec>
      <Command>$py</Command>
      <Arguments>"$script" --login</Arguments>
      <WorkingDirectory>$(Split-Path $script)</WorkingDirectory>
    </Exec>
  </Actions>
</Task>
"@
Register-ScheduledTask -TaskName 'VolumeWakeUnlockGuard' -Xml $loginTaskXml -Force | Out-Null

Write-Host '注册完成。当前登录自愈任务定义：' -ForegroundColor Green
$t = Get-ScheduledTask -TaskName 'VolumeWakeUnlockGuard'
$t.Actions | ForEach-Object { Write-Host ('  ACTION: ' + $_.Execute + ' ' + $_.Arguments) }
$t.Triggers | ForEach-Object {
    Write-Host ('  TRIGGER: ' + $_.CimClass.CimClassName + ' Enabled=' + $_.Enabled)
}
Write-Host ''
Write-Host '完成。08:00/18:00 定时 + 登录/唤醒自愈，均为一次性执行、检查完即退出，无常驻进程。' -ForegroundColor Green
