[CmdletBinding()]
param(
    [string]$Email
)

$ErrorActionPreference = "Stop"

$dockerEndpoint = $env:DOCKER_HOST
if ($env:DOCKER_CONTEXT -or -not $dockerEndpoint) {
    $dockerEndpoint = docker context inspect --format '{{.Endpoints.docker.Host}}'
    if ($LASTEXITCODE -ne 0) { throw "Could not verify the local Docker context." }
}
if ($dockerEndpoint -notmatch '^npipe:/{2,4}\./pipe/') {
    throw "Automatic dashboard sign-in requires a local Windows Docker context."
}

$binding = @(docker port phoenix-v9-web 80/tcp)
if ($LASTEXITCODE -ne 0 -or $binding.Count -ne 1 -or $binding[0] -notmatch '^127\.0\.0\.1:(?<Port>[0-9]+)$') {
    throw "Phoenix nginx must be running with exactly one loopback port."
}
$port = $Matches.Port

$command = @(
    "exec", "phoenix-v9-backend", "/usr/local/bin/docker-entrypoint.sh",
    "python", "-m", "app.security.local_dashboard_login"
)
if ($Email) { $command += @("--", $Email) }
$ticket = docker @command
if ($LASTEXITCODE -ne 0 -or $ticket -isnot [string] -or $ticket -notmatch '^[a-f0-9]{64}$') {
    throw "Phoenix could not issue a dashboard sign-in ticket."
}

Start-Process -FilePath "http://localhost:${port}/login#launch=$ticket"
