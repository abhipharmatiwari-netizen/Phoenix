#Requires -Version 5.1
<#
.SYNOPSIS
    Build and launch the local Phoenix Docker Desktop stack in SHADOW only.
.EXAMPLE
    .\shadow-start-docker-secretstore.ps1 -CheckOnly
.EXAMPLE
    .\shadow-start-docker-secretstore.ps1
.NOTES
    Run from Windows PowerShell with Docker Desktop and SecretStore installed.
    CheckOnly validates the vault, PostgreSQL, existing stack and resolved
    Compose model without writing files, building or starting services.
    This launcher never switches accounts, clears stops or resets positions.
#>
[CmdletBinding()]
param([switch]$CheckOnly)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'
$root = $PSScriptRoot
$check = Join-Path $root 'scripts\ops\check_shadow_deployment.py'
$python = Join-Path $root '.venv\Scripts\python.exe'
$composeArgs = @('compose', '--project-name', 'phoenix-live',
    '-f', (Join-Path $root 'docker-compose.live.single.yml'),
    '-f', (Join-Path $root 'docker-compose.shadow.yml'))
$originalEnv = @{}
$exitCode = 1
$stage = 'prerequisites'

function Stop-ShadowLaunch([string]$Message) {
    $failure = [InvalidOperationException]::new($Message)
    $failure.Data['OperatorMessage'] = $true
    throw $failure
}

function Set-LaunchVariable([string]$Name, [string]$Value) {
    if (-not $originalEnv.ContainsKey($Name)) {
        $originalEnv[$Name] = [Environment]::GetEnvironmentVariable($Name, 'Process')
    }
    [Environment]::SetEnvironmentVariable($Name, $Value, 'Process')
}

function Get-LaunchSecret([string]$Name, [switch]$Optional) {
    try { $value = Get-Secret -Name $Name -AsPlainText -ErrorAction Stop }
    catch { $value = $null }
    if ([string]::IsNullOrWhiteSpace($value)) {
        if ($Optional) { return '' }
        Stop-ShadowLaunch "Missing or unreadable SecretStore entry $Name."
    }
    return [string]$value
}

function Set-LaunchSetting([string]$Name, [string]$Default) {
    $value = [Environment]::GetEnvironmentVariable($Name, 'Process')
    if ([string]::IsNullOrWhiteSpace($value)) { $value = Get-LaunchSecret $Name -Optional }
    if ([string]::IsNullOrWhiteSpace($value)) { $value = $Default }
    Set-LaunchVariable $Name $value
}

function Get-ExternalDirectory([string]$Name, [string]$Default) {
    $path = [Environment]::GetEnvironmentVariable($Name, 'Process')
    if ([string]::IsNullOrWhiteSpace($path)) { $path = $Default }
    $path = [IO.Path]::GetFullPath($path).TrimEnd('\')
    if ($path -eq $root -or $path.StartsWith($root + '\', [StringComparison]::OrdinalIgnoreCase)) {
        Stop-ShadowLaunch "$Name must be outside the checkout."
    }
    Set-LaunchVariable $Name $path
    return $path
}

function Invoke-ShadowDocker {
    param([string[]]$Arguments, [switch]$Capture)
    # Windows PowerShell maps Docker's normal stderr progress to ErrorRecords.
    # Keep native output private, including any rendered Compose configuration.
    $ErrorActionPreference = 'Continue'
    $output = & docker.exe @Arguments 2>$null
    if ($LASTEXITCODE -ne 0) { Stop-ShadowLaunch 'Docker command failed. Check Docker Desktop and the service status.' }
    if ($Capture) { return ($output -join [Environment]::NewLine) }
}

function Assert-ExistingBackend {
    $id = Invoke-ShadowDocker -Arguments @('ps', '-a', '--filter', 'name=^/phoenix-v9-backend$', '--quiet') -Capture
    if (-not $id) { return }
    $info = (Invoke-ShadowDocker -Arguments @('inspect', $id) -Capture | ConvertFrom-Json)[0]
    if ($info.Config.Labels.'com.docker.compose.project' -ne 'phoenix-live' -or
        $info.Config.Labels.'com.docker.compose.project.working_dir' -ne $root) {
        Stop-ShadowLaunch 'The existing backend belongs to a different project or checkout.'
    }
    if ($info.State.Status -notin @('exited','created') -and
        ($info.Config.Env -cnotcontains 'TRADE_MODE=SHADOW' -or
         $info.Config.Env -cnotcontains 'REQUIRE_LIVE_TRADE_MODE=false')) {
        Stop-ShadowLaunch 'An active non-SHADOW backend exists. Reconcile it separately before launching SHADOW.'
    }
    foreach ($path in @('/app/state', '/app/logs')) {
        $matchesPath = @($info.Mounts | Where-Object { $_.Destination -eq $path })
        $expected = if ($path -eq '/app/state') { $env:PHOENIX_STATE_HOST_PATH } else { $env:PHOENIX_LOG_HOST_PATH }
        if ($matchesPath.Count -ne 1 -or $matchesPath[0].Source -ne $expected) {
            Stop-ShadowLaunch 'Existing state or log mounts differ. Preserve the original paths before deploying.'
        }
    }
}

function Set-ShadowSettings {
    # The second read must see changes made while the images were building.
    foreach ($name in @('CAPITAL_LIMITS_JSON','RISK_MAX_DAILY_LOSS')) {
        if ($originalEnv.ContainsKey($name)) {
            Set-LaunchVariable $name $originalEnv[$name]
        }
    }
    # Pass the real password only to the local Python helper. The two Compose
    # jobs use the mounted file. The shared manifest needs a nonempty value.
    Set-LaunchVariable 'CONTROL_PLANE_PG_PASSWORD_HOST' $secrets.control_plane_pg_password
    try {
        $raw = & $python -I -B $check settings 2>$null
        $rc = $LASTEXITCODE
    } finally {
        Set-LaunchVariable 'CONTROL_PLANE_PG_PASSWORD_HOST' 'file-mounted'
    }
    $settings = $raw | ConvertFrom-Json
    if ($rc -ne 0) { Stop-ShadowLaunch $settings.error }
    if ($settings.broker_credentials_ready -ne $true) { Stop-ShadowLaunch 'Broker configuration is incomplete.' }
    foreach ($name in @('CLIENT_LOCAL_IP','CLIENT_PUBLIC_IP','MAC_ADDRESS','CAPITAL_LIMITS_JSON','RISK_MAX_DAILY_LOSS')) {
        Set-LaunchVariable $name $settings.$name
    }
}

function Assert-ShadowCompose {
    $model = Invoke-ShadowDocker -Arguments ($composeArgs + @('config', '--format', 'json')) -Capture | ConvertFrom-Json
    $backend = $model.services.backend
    $vars = $backend.environment
    if ($model.name -cne 'phoenix-live' -or $backend.container_name -cne 'phoenix-v9-backend' -or
        $vars.TRADE_MODE -cne 'SHADOW' -or $vars.REQUIRE_LIVE_TRADE_MODE -cne 'false') {
        Stop-ShadowLaunch 'Compose did not resolve to the required SHADOW backend.'
    }
    foreach ($flag in @('ENABLE_MULTI_HUB', 'USE_HUB_ROUTER', 'LEADER_LEASE_ENABLED',
        'ENABLE_RISK_CHECKS', 'RISK_ENABLE_DAILY_LOSS', 'ENABLE_CAPITAL_CHECKS',
        'PROFIT_LOCK_ENABLED', 'POSITION_TRAILING_LOCK_ENABLED', 'ORDER_SUBMISSION_OUTBOX_REQUIRED',
        'ORDER_ROUTER_ENFORCE_GLOBAL_KILL_SWITCH')) {
        if ($vars.$flag -cne 'true') { Stop-ShadowLaunch "Required protection is disabled ($flag)." }
    }
    if ($vars.SCHEMA_CHECK_MODE -cne 'strict' -or $vars.CAPITAL_MARGIN_CHECK_MODE -cne 'enforce') {
        Stop-ShadowLaunch 'Strict schema validation and enforced margin checks are required.'
    }
    foreach ($name in @('migrator','db-preflight')) {
        $job = $model.services.$name
        if ($job.environment.PGPASSWORD -ne '' -or
            $job.secrets.source -notcontains 'control_plane_pg_password' -or
            ($job.entrypoint -join ' ') -notmatch '/run/secrets/control_plane_pg_password') {
            Stop-ShadowLaunch 'PostgreSQL jobs must use the mounted password.'
        }
    }
    foreach ($key in $secrets.Keys) {
        if ($backend.secrets.source -notcontains $key -or
            [IO.Path]::GetFullPath($model.secrets.$key.file) -ne (Join-Path $env:PHX_SECRET_DIR $key)) {
            Stop-ShadowLaunch 'Required backend secret mount is missing or redirected.'
        }
    }
}

function Write-ShadowSecrets {
    # Use a private directory separate from LIVE and keep the source files
    # available for Docker Desktop restarts. Fail if the ACL cannot be set.
    $directory = $env:PHX_SECRET_DIR
    [void][IO.Directory]::CreateDirectory($directory)
    if ((Get-Item -LiteralPath $directory).Attributes -band [IO.FileAttributes]::ReparsePoint) {
        Stop-ShadowLaunch 'The SHADOW secret directory must not be a link.'
    }
    $user = [Security.Principal.WindowsIdentity]::GetCurrent().User
    $acl = [Security.AccessControl.DirectorySecurity]::new()
    $acl.SetAccessRuleProtection($true, $false)
    $rule = [Security.AccessControl.FileSystemAccessRule]::new(
        $user, 'FullControl', 'ContainerInherit,ObjectInherit', 'None', 'Allow')
    $acl.AddAccessRule($rule)
    # Persist only access rules. Set-Acl can require audit privileges here.
    $dirInfo = [IO.DirectoryInfo]::new($directory)
    if ($PSVersionTable.PSEdition -eq 'Desktop') {
        $dirInfo.SetAccessControl($acl)
    } else {
        [IO.FileSystemAclExtensions]::SetAccessControl($dirInfo, $acl)
    }
    $encoding = [Text.UTF8Encoding]::new($false)
    foreach ($key in $secrets.Keys) {
        $file = Join-Path $directory $key
        $temp = Join-Path $directory ([Guid]::NewGuid().ToString('N'))
        try {
            [IO.File]::WriteAllText($temp, $secrets[$key], $encoding)
            if ([IO.File]::Exists($file)) {
                if ((Get-Item -LiteralPath $file).Attributes -band [IO.FileAttributes]::ReparsePoint) {
                    Stop-ShadowLaunch 'A secret file must not be a link.'
                }
                if ([IO.File]::ReadAllText($file, $encoding) -cne $secrets[$key]) {
                    [IO.File]::Replace($temp, $file, [System.Management.Automation.Language.NullString]::Value)
                }
            } else {
                [IO.File]::Move($temp, $file)
            }
        } finally {
            if ([IO.File]::Exists($temp)) { [IO.File]::Delete($temp) }
        }
    }
}

function Wait-ShadowRuntime {
    $deadline = [DateTime]::UtcNow.AddMinutes(5)
    $probe = Get-Content -Raw -LiteralPath $check
    $lastStatus = ''
    do {
        $raw = $probe | & docker.exe exec -i phoenix-v9-backend python -I -B - runtime 2>$null
        $rc = $LASTEXITCODE
        if (-not $raw) { Stop-ShadowLaunch 'Could not reach the backend runtime check.' }
        $result = $raw | ConvertFrom-Json
        if ($rc -ne 0) { Stop-ShadowLaunch $result.error }
        if ($result.ready -eq $true -and $result.runners -gt 0) {
            Write-Host "SHADOW verified. $($result.runners) runner(s) active. Dashboard http://127.0.0.1/"
            return
        }
        $status = $result.reasons -join ', '
        if ($status -ne $lastStatus) {
            Write-Host "SHADOW is running with readiness on hold ($status)."
            $lastStatus = $status
        }
        if ($result.reasons -contains 'kill_switch_active_or_divergent') {
            Stop-ShadowLaunch 'Check the Safety page. This launcher never clears a kill switch.'
        }
        Start-Sleep -Seconds 5
    } while ([DateTime]::UtcNow -lt $deadline)
    Stop-ShadowLaunch 'SHADOW has not confirmed readiness. Inspect the Safety page and /readyz.'
}

Push-Location -LiteralPath $root
try {
    Set-LaunchVariable 'TRADE_MODE' 'SHADOW'
    Set-LaunchVariable 'REQUIRE_LIVE_TRADE_MODE' 'false'
    Set-LaunchVariable 'BROKER_SECRET_BACKEND' 'postgres'
    Set-LaunchVariable 'COMPOSE_DISABLE_ENV_FILE' '1'
    Set-LaunchVariable 'COMPOSE_ENV_FILES' ''
    foreach ($file in @($composeArgs[4], $composeArgs[6], $check)) {
        if (-not (Test-Path -LiteralPath $file -PathType Leaf)) { Stop-ShadowLaunch 'Missing launcher dependency or Compose file.' }
    }
    if (-not (Test-Path -LiteralPath $python)) { $python = (Get-Command python.exe).Source }
    $state = Get-ExternalDirectory 'PHOENIX_STATE_HOST_PATH' 'C:\ProgramData\phoenix\state'
    $logs = Get-ExternalDirectory 'PHOENIX_LOG_HOST_PATH' 'C:\ProgramData\phoenix\logs'
    $secretFolder = Join-Path ([Environment]::GetFolderPath('LocalApplicationData')) 'Phoenix\shadow-secrets'
    Set-LaunchVariable 'PHX_SECRET_DIR' $secretFolder
    Assert-ExistingBackend

    $stage = 'Windows SecretStore'
    Import-Module Microsoft.PowerShell.SecretManagement
    Import-Module Microsoft.PowerShell.SecretStore
    if ((Get-SecretStoreConfiguration).Authentication -ne 'None') {
        $passphrase = Read-Host 'Enter SecretStore password' -AsSecureString
        try { Unlock-SecretStore -Password $passphrase }
        finally { $passphrase.Dispose() }
    }
    $secrets = @{
        admin_api_key = Get-LaunchSecret 'ADMIN_API_KEY'
        demo_auth_token_secret = Get-LaunchSecret 'DEMO_AUTH_TOKEN_SECRET'
        control_plane_pg_password = Get-LaunchSecret 'CONTROL_PLANE_PG_PASSWORD'
        admin_kill_switch_override = Get-LaunchSecret 'ADMIN_KILL_SWITCH_OVERRIDE'
        angel_postback_token = Get-LaunchSecret 'ANGEL_POSTBACK_TOKEN' -Optional
    }
    Set-LaunchSetting 'CONTROL_PLANE_PG_HOST' 'host.docker.internal'
    Set-LaunchSetting 'CONTROL_PLANE_PG_PORT' '5432'
    Set-LaunchSetting 'CONTROL_PLANE_PG_DB' 'phoenix'
    Set-LaunchSetting 'CONTROL_PLANE_PG_USER' 'phoenix_app'
    Set-LaunchSetting 'CONTROL_PLANE_PG_SSLMODE' 'prefer'
    Set-LaunchSetting 'HUB_DEFAULT_TENANT_ID' 'tenant-1'
    Set-LaunchSetting 'HUB_DEFAULT_BROKER_ACCOUNT_ID' 'A1'

    $stage = 'PostgreSQL account, subscription and risk preflight'
    Set-ShadowSettings
    $stage = 'SHADOW configuration validation'
    Assert-ShadowCompose
    Write-Host 'SHADOW configuration and database checks passed.'
    if ($CheckOnly) {
        Write-Host 'Check only. No containers or secret files changed.'
    } else {
        $stage = 'image build'
        Write-Host 'Building backend and web images before replacing any services...'
        Invoke-ShadowDocker -Arguments ($composeArgs + @('build', 'backend', 'nginx'))
        $stage = 'final SHADOW preflight'
        Assert-ExistingBackend
        Set-ShadowSettings
        Assert-ShadowCompose
        $stage = 'private secret and state directories'
        [void][IO.Directory]::CreateDirectory($state)
        [void][IO.Directory]::CreateDirectory($logs)
        Write-ShadowSecrets
        $stage = 'Docker startup and migrations'
        Write-Host 'Starting the SHADOW stack with database migration and preflight checks...'
        Invoke-ShadowDocker -Arguments ($composeArgs + @('up', '-d', '--no-build', '--force-recreate', '--wait', '--wait-timeout', '300'))
        $stage = 'SHADOW runtime checks'
        Wait-ShadowRuntime
    }
    $exitCode = 0
} catch {
    # Never echo native stderr, raw JSON, credentials or an API response.
    $detail = if ($_.Exception.Data['OperatorMessage']) {
        $_.Exception.Message
    } else { 'Verify the required tools, permissions and settings.' }
    Write-Host "SHADOW launch stopped during $stage. $detail" -ForegroundColor Red
} finally {
    foreach ($name in $originalEnv.Keys) {
        [Environment]::SetEnvironmentVariable($name, $originalEnv[$name], 'Process')
    }
    Pop-Location
}
exit $exitCode
