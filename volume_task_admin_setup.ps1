# ============================================================
# 每日音量计划任务 - 管理员一次性安装脚本
# 用法：右键此文件 -> 使用 PowerShell 运行（以管理员身份）
# 作用：把任务「音量-每日0800静音」改为 --boot，
#       并追加「登录时」「睡眠恢复时」触发器
# 日志：C:\Users\fox\Scripts\volume_schedule.log
# ============================================================

$ErrorActionPreference = 'Stop'
$taskName = '音量-每日0800静音'
$backupXml = Join-Path $PSScriptRoot 'volume_mute_task_backup_20261225.xml'

if (-not ([Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()).IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) {
    Write-Host '请以管理员身份运行此脚本！' -ForegroundColor Red
    exit 1
}

# 从原始备份出发构造新定义（若备份丢失则从当前任务导出）
if (Test-Path $backupXml) {
    $xml = [System.IO.File]::ReadAllText($backupXml).TrimStart([char]0xFEFF)
} else {
    $xml = Export-ScheduledTask -TaskName $taskName
}

# 1) 动作 --apply -> --boot
$xml = $xml.Replace('"C:\Users\fox\Scripts\volume_schedule.py" --apply', '"C:\Users\fox\Scripts\volume_schedule.py" --boot')

# 2) 更新描述
$xml = $xml.Replace(
    '每日 08:00 及以后静音一次；作用于全部播放设备（含未激活设备），避免默认设备切换后漏静音；脚本自身保证每天只执行一次',
    '开机/登录/睡眠唤醒后按时间段自愈静音；08:00 定时兜底；按实际状态补静音；日志见 volume_schedule.log'
)

# 3) 追加 LogonTrigger + EventTrigger(睡眠恢复 Kernel-Power 107)
$sub = '&lt;QueryList&gt;&lt;Query Id="0" Path="System"&gt;&lt;Select Path="System"&gt;*[System[Provider[@Name=''Microsoft-Windows-Kernel-Power''] and EventID=107]]&lt;/Select&gt;&lt;/Query&gt;&lt;/QueryList&gt;'
$inject = @"
    <LogonTrigger>
      <Enabled>true</Enabled>
    </LogonTrigger>
    <EventTrigger>
      <Enabled>true</Enabled>
      <Subscription>$sub</Subscription>
    </EventTrigger>
"@
if ($xml -notmatch 'LogonTrigger') {
    $xml = $xml.Replace('<Triggers>', '<Triggers>' + $inject)
}

Register-ScheduledTask -TaskName $taskName -Xml $xml -Force | Out-Null
Write-Host '注册完成。当前任务定义：' -ForegroundColor Green

$t = Get-ScheduledTask -TaskName $taskName
$t.Actions | ForEach-Object { Write-Host ('  ACTION: ' + $_.Execute + ' ' + $_.Arguments) }
$t.Triggers | ForEach-Object {
    Write-Host ('  TRIGGER: ' + $_.CimClass.CimClassName + ' Enabled=' + $_.Enabled + ' Start=' + $_.StartBoundary + ' Subscription=' + $_.Subscription)
}
Write-Host ''
Write-Host '完成。现在登录、睡眠唤醒、每天 08:00 都会检查时间段并执行对应动作。' -ForegroundColor Green
Read-Host '按 Enter 退出'
