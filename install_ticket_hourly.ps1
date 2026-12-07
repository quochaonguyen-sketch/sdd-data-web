$ErrorActionPreference = 'Stop'
$taskRoot = $PSScriptRoot
$taskName = 'SDD Ticket API Hourly'
$taskPython = Join-Path $taskRoot '.venv\Scripts\pythonw.exe'
if (-not (Test-Path -LiteralPath $taskPython)) { throw 'The local Python environment is missing.' }
if ((Get-TimeZone).Id -ne 'SE Asia Standard Time') { throw 'Set the task host timezone to Vietnam before installing this schedule.' }
$existing = Get-ScheduledTask -TaskName $taskName -ErrorAction SilentlyContinue
if ($existing) {
    $backupDir = Join-Path $taskRoot 'data\task-backups'
    New-Item -ItemType Directory -Path $backupDir -Force | Out-Null
    Export-ScheduledTask -TaskName $taskName | Set-Content -LiteralPath (Join-Path $backupDir "ticket-hourly-$(Get-Date -Format yyyyMMddTHHmmss).xml") -Encoding UTF8
    if ($existing.State -eq 'Running') { throw 'The existing ticket task is running; retry installation after it finishes.' }
}
$triggers = @(6..21 | ForEach-Object { New-ScheduledTaskTrigger -Daily -At ([datetime]::Today.AddHours($_)) })
$action = New-ScheduledTaskAction -Execute $taskPython -Argument '-X utf8 -m sdd_data.ticket_hourly' -WorkingDirectory $taskRoot
$principal = New-ScheduledTaskPrincipal -UserId ([System.Security.Principal.WindowsIdentity]::GetCurrent().Name) -LogonType Interactive -RunLevel Limited
$settings = New-ScheduledTaskSettingsSet -MultipleInstances IgnoreNew -ExecutionTimeLimit (New-TimeSpan -Minutes 56) -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries
Register-ScheduledTask -TaskName $taskName -Action $action -Trigger $triggers -Principal $principal -Settings $settings -Description 'Sync SPX tickets hourly at 06:00 through 21:00 Vietnam time daily. No runs from 22:00 to 06:00; existing runs stop by 22:00.' -Force | Out-Null
$task = Get-ScheduledTask -TaskName $taskName
$hours = @($task.Triggers | ForEach-Object { ([datetime]$_.StartBoundary).Hour } | Sort-Object)
if (($hours -join ',') -ne ((6..21) -join ',')) { throw 'The installed schedule does not match 06:00-21:00.' }
if ($task.Settings.StartWhenAvailable -or $task.Settings.MultipleInstances -ne 'IgnoreNew') { throw 'The installed task has unexpected catch-up/overlap settings.' }
[pscustomobject]@{TaskName=$task.TaskName; State=$task.State; Hours=($hours -join ','); NextRun=(Get-ScheduledTaskInfo -TaskName $taskName).NextRunTime}
