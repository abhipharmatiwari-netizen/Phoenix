# Install a finite, per-user review schedule on a Docker Desktop host in India.
[CmdletBinding()]
param(
    [Parameter(Mandatory = $true)]
    [ValidatePattern('^\d{4}-\d{2}-\d{2}$')]
    [string]$StartDate,
    [switch]$Preview
)

$ErrorActionPreference = 'Stop'
$root = (Resolve-Path -LiteralPath (Join-Path $PSScriptRoot '..\..')).Path
$python = (Resolve-Path -LiteralPath (Join-Path $root '.venv\Scripts\python.exe')).Path
$review = (Resolve-Path -LiteralPath (Join-Path $PSScriptRoot 'shadow_session_review.py')).Path
if ([TimeZoneInfo]::Local.Id -ne 'India Standard Time') {
    throw 'This local schedule requires the India Standard Time Windows time zone.'
}
$dates = & $python -I -B $review --plan $StartDate
if ($LASTEXITCODE -ne 0 -or $dates -notmatch '^\d{4}-\d\d-\d\d(,\d{4}-\d\d-\d\d){9}$') {
    throw 'Could not establish ten session dates.'
}
$name = "Phoenix SHADOW reviews $StartDate"
$action = New-ScheduledTaskAction -Execute $python -WorkingDirectory $root -Argument (
    '-I -B "{0}" --dates {1}' -f $review, $dates
)
$triggers = foreach ($day in ($dates -split ',')) {
    $date = [datetime]::ParseExact($day, 'yyyy-MM-dd', [Globalization.CultureInfo]::InvariantCulture)
    # Seven hourly invocations from 09:00 through 15:00. The closing
    # interval is 30 minutes. The last trigger retries incomplete reporting.
    New-ScheduledTaskTrigger -Once -At $date.AddHours(9) -RepetitionInterval (New-TimeSpan -Hours 1) -RepetitionDuration (New-TimeSpan -Minutes 390)
    New-ScheduledTaskTrigger -Once -At $date.AddMinutes(930)
    New-ScheduledTaskTrigger -Once -At $date.AddMinutes(940)
}
if ($triggers.Count -ne 30) { throw 'Unexpected trigger count.' }
Write-Output "Sessions in IST $dates"
if ($Preview) { return }
if (Get-ScheduledTask -TaskName $name -ErrorAction SilentlyContinue) { throw 'Schedule already exists.' }
$principal = New-ScheduledTaskPrincipal -UserId ([Security.Principal.WindowsIdentity]::GetCurrent().Name) -LogonType Interactive -RunLevel Limited
$settings = New-ScheduledTaskSettingsSet -MultipleInstances IgnoreNew -StartWhenAvailable -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -ExecutionTimeLimit (New-TimeSpan -Minutes 9)
$null = Register-ScheduledTask -TaskName $name -Description 'Review local SHADOW logs hourly. Save end-of-day findings and record distinct issues in Phoenix.' -Action $action -Trigger $triggers -Principal $principal -Settings $settings
$registered = Get-ScheduledTask -TaskName $name
if ($registered.Triggers.Count -ne 30 -or $registered.Actions.Execute -ne $python -or $registered.Actions.Arguments -ne $action.Arguments) {
    throw 'Schedule registration could not be verified.'
}
Get-ScheduledTaskInfo -TaskName $name | Select-Object TaskName,NextRunTime
