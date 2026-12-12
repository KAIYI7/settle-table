<#
.SYNOPSIS
    Registers the nightly SettleTable off-host backup as a Windows scheduled task.

.DESCRIPTION
    The task runs "offsite_backup.py run" as the current user, only while that user is logged on:
    the stored passphrase, Docker Desktop and the Google Drive letter all belong to that session.
    If the laptop is asleep at the start time, the backup runs soon after it wakes.

    Run "offsite_backup.py setup" first. Preview with -WhatIf. Remove with -Unregister.

.EXAMPLE
    .\tools\Register-OffsiteBackupTask.ps1 -At 04:00
#>
[CmdletBinding(SupportsShouldProcess)]
param(
    [datetime]$At = '04:00',
    [string]$StateDir = (Join-Path $HOME 'SettleTableBackups\offsite-automation'),
    [string]$TaskName = 'SettleTable Offsite Backup',
    [switch]$Unregister
)

$ErrorActionPreference = 'Stop'

if ($Unregister) {
    if ($PSCmdlet.ShouldProcess($TaskName, 'Remove scheduled task')) {
        Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false
        Write-Host "Removed '$TaskName'. Existing backups were not touched."
    }
    return
}

$script = Join-Path $PSScriptRoot 'offsite_backup.py'
if ($script -like '*\.claude\worktrees\*') {
    throw "Run this from the main checkout. '$PSScriptRoot' is a temporary worktree, and the task would break when it is removed."
}
if (-not (Test-Path -LiteralPath $StateDir)) { throw "Setup has not been completed: $StateDir does not exist." }
# Absolute and without a trailing backslash, which would escape the closing quote in the task's arguments.
$StateDir = (Resolve-Path -LiteralPath $StateDir).ProviderPath.TrimEnd('\')
foreach ($file in 'config.json', 'passphrase.dpapi') {
    if (-not (Test-Path -LiteralPath (Join-Path $StateDir $file))) {
        throw "Setup has not been completed: $file is missing from $StateDir. Run 'py -3.14 tools\offsite_backup.py setup' first."
    }
}

# Use the interpreter itself, so the task does not depend on PATH.
$python = & py -3.14 -c 'import sys; print(sys.executable)'
if ($LASTEXITCODE -ne 0 -or -not (Test-Path -LiteralPath $python)) { throw 'Python 3.14 was not found.' }

$action = New-ScheduledTaskAction -Execute $python `
    -Argument "`"$script`" --state-dir `"$StateDir`" run" `
    -WorkingDirectory (Split-Path $PSScriptRoot)
$trigger = New-ScheduledTaskTrigger -Daily -At $At
$settings = New-ScheduledTaskSettingsSet -StartWhenAvailable -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries `
    -MultipleInstances IgnoreNew -ExecutionTimeLimit (New-TimeSpan -Hours 3)
$principal = New-ScheduledTaskPrincipal -UserId ([Security.Principal.WindowsIdentity]::GetCurrent().Name) `
    -LogonType Interactive -RunLevel Limited

if ($PSCmdlet.ShouldProcess("$TaskName, daily at $($At.ToString('HH:mm')): $python $($action.Arguments)", 'Register scheduled task')) {
    Register-ScheduledTask -TaskName $TaskName -Action $action -Trigger $trigger -Settings $settings `
        -Principal $principal -Description 'Encrypted off-host backup of SettleTable (tools/offsite_backup.py).' -Force | Out-Null
    Write-Host "Registered '$TaskName', daily at $($At.ToString('HH:mm'))."
    Write-Host "Try it now:  Start-ScheduledTask -TaskName '$TaskName'"
    Write-Host "Then check:  py -3.14 tools\offsite_backup.py status"
}
