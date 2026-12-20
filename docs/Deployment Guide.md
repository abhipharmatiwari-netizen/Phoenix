# Deployment Guide

Phoenix on Windows with Docker Desktop and an existing PostgreSQL database

Operator edition · Checked on 18 December 2026 · Times use India time (IST) unless marked UTC

> **LIVE trading warning.** The file named `start-docker-secretstore.cmd` builds and starts a system that can send real orders. It also stops the existing stack before it builds. If you only want the dashboard or a health check, use section 1. Opening this guide runs nothing.

## 1. Choose the right action

| What you want to do | Where to go |
| --- | --- |
| Open the dashboard or see whether Phoenix is running | Use the quick check below |
| Check the morning session, prices, orders and safeguards | Sections 6 and 7 |
| Install the tools or prepare a replacement PC | Sections 2 and 3 |
| Deploy the approved version from this folder | Sections 4, 5 and 6 in order |
| Understand what double-clicking changes | Section 5 |
| Restart the same version or stop for maintenance | Section 8 |
| Investigate errors, a frozen screen or stale prices | Sections 9 and 10 |
| Recover from a failed release | Section 11 |
| Review the 18 December incident and baseline | Section 12 |

### Your first PowerShell window

Sign in with the Windows account that normally runs Phoenix. Open **Start**, type **Windows PowerShell** and open it. The window normally shows a prompt beginning with `PS`. Start Docker Desktop and wait for the engine to run. Use Linux containers. Leave Docker Desktop running.

Copy one command block at a time. Paste it into PowerShell and press Enter. If you see `>>`, PowerShell is waiting for the rest of a command. Press Ctrl+C and paste the whole block again. Run the first line again whenever you open a new window. A red error is a reason to stop and read section 10.

```powershell
Set-Location -LiteralPath 'D:\0 AMP\Phoenix'
docker ps -a --filter "name=phoenix-v9" --format "table {{.Names}}\t{{.Status}}\t{{.Image}}"
```

Look for `phoenix-v9-backend` and `phoenix-v9-web`. Both should say `Up` and `healthy`. If they say `starting`, wait and check again. If they say `Paused`, see section 8. If neither appears, confirm the Docker context before deploying.

```powershell
Invoke-RestMethod -Uri 'http://localhost/readyz' -TimeoutSec 10 |
    Select-Object ready, reason
```

Expect `ready` to be `True`. A blank reason is normal on success. If it fails, go to sections 6 and 10. This public result omits internal details.

### Open the dashboard without restarting

Open [http://localhost](http://localhost) in your browser and sign in. For one-time administrator sign-in on the authorized local PC, run this from the Phoenix folder or double-click `open-local-dashboard.cmd`. Keep the sign-in window and browser address private.

```powershell
.\open-local-dashboard.cmd
```

The dashboard uses port 80 on this PC. Port 8080 is internal to Docker. A closed browser or PowerShell window does not stop Phoenix.

### What the names mean

- **Image** means the packaged software. **Container** means a running or stopped copy of an image. Rebuilding can change what future containers run.
- **Backend** runs the trading logic, risk checks, broker connection and API. **Web** runs nginx, which serves the dashboard and passes requests to the backend.
- **PostgreSQL** stores accounts, trades, settings and recovery records on Windows. **SecretStore** holds sensitive startup values for the Windows user.
- **Flat** means the broker shows zero open quantity on every contract. Check pending orders separately. An order waiting for its trigger can open a position later.
- **Stale** means the last successful update is too old or missing. A green container alone cannot prove prices or orders are current.

## 2. Prepare the computer

Skip installation on a working PC. These checks are safe while Phoenix is running.

```powershell
Set-Location -LiteralPath 'D:\0 AMP\Phoenix'
Get-Command git, docker, python | Select-Object Name, Source
git --version
docker context show
docker version --format 'Client {{.Client.Version}} | Server {{.Server.Version}} | {{.Server.Os}}'
docker compose version
python --version
python -I -c "import psycopg; print('Postgres driver', psycopg.__version__)"
Get-Service -Name 'postgresql*' | Select-Object Name, Status
Test-NetConnection -ComputerName 127.0.0.1 -Port 5432 -InformationLevel Quiet
Get-PSDrive -Name C,D | Select-Object Name, Free
```

Expect both Docker versions, a Linux server, a working `docker compose` command, a Python version and a psycopg version. The Windows database service should be running and the port check should return `True`. The port check tests Windows only. It does not test the route from Docker, credentials or database permissions. Keep enough free space on both drives for the build, logs and backup.

### If starting on a new computer

Use only a PC approved for the trading account. Arrange a maintenance window. Keep the previous trading worker stopped before enabling another worker for the same account. Confirm which computer owns the database and which broker network identity is approved.

Install missing programs only. These Windows Package Manager commands are for a new PC. Follow any installation or restart prompts. Open a new PowerShell window afterwards. If `winget` is unavailable, use your organization's approved installers.

```powershell
winget install --id Git.Git --exact
winget install --id Docker.DockerDesktop --exact
winget install --id Python.Python.3.12 --exact
```

Open Docker Desktop and finish its Windows setup. If prompted for WSL, follow Docker Desktop's setup instructions. Confirm `docker version` shows the server before continuing. The host Python runs a database helper. Docker supplies its own Python for the application. The operator PC used Python 3.14.2 with psycopg 3.3.2. The backend image uses Python 3.12.

```powershell
python -m pip install --user "psycopg[binary]==3.3.2"
python -I -c "import psycopg; print(psycopg.__version__)"
```

The launcher calls `python`. Install the driver for the same interpreter that command selects. A Python virtual environment activated in one window may be missing when you double-click a file.

**Only if the checkout does not exist**, make the parent folder and clone the repository using your approved GitHub sign-in. Do not put a token in the URL. If the destination already exists, use section 4.

```powershell
New-Item -ItemType Directory -Force -Path 'D:\0 AMP' | Out-Null
git clone https://github.com/abhipharmatiwari-netizen/Phoenix.git 'D:\0 AMP\Phoenix'
Set-Location -LiteralPath 'D:\0 AMP\Phoenix'
git status --short --branch
```

**A blank database cannot bootstrap this launcher.** This installation uses PostgreSQL 18 on Windows. Docker's `postgres:16-alpine` image runs setup commands against that server. It does not contain the production database. On a replacement PC, have the database owner restore the approved backup, roles and permissions, configure Docker access and verify the account records before section 4. Do not create a second empty trading database or expose port 5432 to the internet.

The account owner must verify the tenant, enabled broker account, active subscription dates and mode, strategy settings, capital limits, daily loss limit and broker credentials. The deployment helper reads `broker_accounts` and `broker_credentials` before it runs migrations. A broker-approved network identity is also required. Use [the broker credentials runbook](runbooks/update_broker_credentials.md) with the database owner.

## 3. Check SecretStore and access

Use the normal operator's Windows account. The vault belongs to that user. Keep secrets out of chat, screenshots, Git, command history and files in the project. Never run a command that dumps an entire container configuration, all environment variables or a secret's contents to the screen.

```powershell
Get-Module -ListAvailable -Name Microsoft.PowerShell.SecretManagement,Microsoft.PowerShell.SecretStore |
    Select-Object Name, Version
```

If a module is missing, install it once for this Windows user. Follow the approved PowerShell repository prompts.

```powershell
Install-Module -Name Microsoft.PowerShell.SecretManagement -Scope CurrentUser
Install-Module -Name Microsoft.PowerShell.SecretStore -Scope CurrentUser
```

Now check the vault.

```powershell
Import-Module Microsoft.PowerShell.SecretManagement
Import-Module Microsoft.PowerShell.SecretStore
Get-SecretVault | Select-Object Name, ModuleName
Get-SecretStoreConfiguration | Select-Object Scope, Authentication, Interaction
```

Only for a **new** vault, with the operator's approval, register `LocalStore` if it is missing. Follow the private setup prompts. Never reset an existing store. Where multiple vaults exist, confirm the intended vault with the owner because the launcher looks up names without selecting a specific vault.

```powershell
Register-SecretVault -Name LocalStore -ModuleName Microsoft.PowerShell.SecretStore -DefaultVault
```

If the vault uses a password, unlock it in the current window when prompted. Skip the next block if the store already unlocks automatically. A vault password, dashboard password and kill-switch override serve different purposes.

```powershell
Unlock-SecretStore -Password (Read-Host 'SecretStore password' -AsSecureString)
```

Check the names without reading their contents onto the screen.

```powershell
$required = @('ADMIN_API_KEY','DEMO_AUTH_TOKEN_SECRET','CONTROL_PLANE_PG_PASSWORD',
              'ANGEL_POSTBACK_TOKEN','ADMIN_KILL_SWITCH_OVERRIDE')
$available = @(Get-SecretInfo -Vault LocalStore | Select-Object -ExpandProperty Name)
foreach ($name in $required) {
    [pscustomobject]@{Name=$name; Present=($name -in $available)}
}
```

| Secret name | Purpose |
| --- | --- |
| `ADMIN_API_KEY` | Local administrative checks and evidence |
| `DEMO_AUTH_TOKEN_SECRET` | Dashboard authentication tokens |
| `CONTROL_PLANE_PG_PASSWORD` | PostgreSQL login for the application |
| `ANGEL_POSTBACK_TOKEN` | Broker callback verification. The launcher warns and writes an empty file if absent. Investigate before relying on callbacks |
| `ADMIN_KILL_SWITCH_OVERRIDE` | Controlled emergency recovery. Its presence does not clear a kill switch |

If a value is missing, get the approved value through the operator's secure process. An authorized administrator can use the following block **once per missing value**. This avoids printing the value or placing a password in command history. It refuses to overwrite existing entries. Do not invent replacement keys. Confirm the correct Windows account and vault first.

```powershell
$allowed = @('ADMIN_API_KEY','DEMO_AUTH_TOKEN_SECRET','CONTROL_PLANE_PG_PASSWORD',
             'ANGEL_POSTBACK_TOKEN','ADMIN_KILL_SWITCH_OVERRIDE')
$name = Read-Host 'Enter one missing secret NAME from the table'
if ($name -notin $allowed) { throw 'Unrecognized name' }
if (Get-SecretInfo -Vault LocalStore -Name $name) { throw 'Already exists. Stop here.' }
$value = Read-Host 'Enter the approved value privately' -AsSecureString
try {
    if ($value.Length -eq 0) { throw 'Empty value' }
    Set-Secret -Vault LocalStore -Name $name -Secret $value
} finally {
    $value.Dispose()
    Remove-Variable value -ErrorAction SilentlyContinue
}
```

On the reviewed PC the store reported `Authentication=None`, so the launcher currently skips a separate vault password challenge. Protect the operator account and ask its owner to review that choice. Do not change vault authentication during a live session.

The launcher writes five files under `$env:TEMP\phx-secrets`. Leave them in place while the containers exist. Temporary-file cleaning can break the next start. If the launcher reports an access-control warning, stop treating the deployment as approved and have the owner check permissions. Keep the Windows session locked when unattended.

## 4. Before touching a LIVE deployment

### Decide whether it is safe to interrupt Phoenix

1. Use a planned maintenance window. Get authorization for LIVE trading and confirm no other machine will run this account.
2. Open the broker's own application independently. Check positions, orders waiting for triggers, pending modifications, and today's trade book. Confirm zero exposure and no active orders. Record the time. Compare with Phoenix.
3. If an order or position is active, unknown or disputed, stop the maintenance procedure. Ask the authorized trading operator to manage it through the broker. Stopping software may remove automated protection while an order stays active.
4. Check that no kill switch, unresolved ownership problem or failed reconciliation is being bypassed. Never override a kill switch just to make a release check pass.
5. Confirm the Windows clock, date and time zone. Keep the PC powered, awake and online for the whole session. A sleeping PC cannot supervise orders.
6. Confirm there is a usable database backup and the existing state directory is intact. Record the current commit and image IDs. Keep this information private. A local Docker restart can replace a process even when Docker reports a restart count of zero.

```powershell
Set-Location -LiteralPath 'D:\0 AMP\Phoenix'
Get-Date -Format o
Get-TimeZone
git status --short --branch
git log -1 --oneline
docker compose ls
docker image ls phoenix
docker ps -a --filter "name=phoenix-v9" --format "table {{.Names}}\t{{.Status}}\t{{.Image}}"
Get-Item -LiteralPath 'C:\ProgramData\phoenix\state\risk_positions.json' |
    Select-Object Name, Length, LastWriteTime
```

On a previously working installation, investigate a missing or empty risk file before continuing. On a completely new machine it may not exist yet. Confirm the intended paths first. Never copy another trading day's risk file over a live one.

For an existing backend, record the image ID, start time and the two non-secret data mounts. The start time from Docker uses UTC.

```powershell
docker inspect --format '{{.Name}} {{.Image}} {{.State.StartedAt}} restarts={{.RestartCount}}' phoenix-v9-backend phoenix-v9-web
$backend = (docker inspect phoenix-v9-backend | ConvertFrom-Json)[0]
$backend.Mounts | Where-Object { $_.Destination -in @('/app/state','/app/logs') } |
    Select-Object Source, Destination
Remove-Variable backend
```

The standard state and log paths are `C:\ProgramData\phoenix\state` and `C:\ProgramData\phoenix\logs`. If they differ, have the owner confirm the overrides before proceeding. The launcher may copy legacy risk files from the checkout when a target file is missing.

### Check the code you will build

The launcher builds files currently on disk. It does not run `git pull`. A local edit can change the image even if it has never been committed. Look for unexpected changes to code, strategy settings or Compose files. Keep generated evidence files. Never use a hard reset, clean command or forced checkout to clear a warning.

```powershell
git fetch --no-tags origin main
git status --short --branch
git rev-list --left-right --count HEAD...origin/main
git log --oneline HEAD..origin/main
```

Two zeros mean the current commit and remote main agree. The first number counts local-only commits, the second remote-only commits. If you have local commits, unexpected changes, a different branch or a failed fetch, stop and check with the owner. For an approved update **only when on main with a clean working tree and no local-only commits**, use the next block. Skip it when deploying the approved version already present.

```powershell
if ((git branch --show-current) -ne 'main') { throw 'Expected main' }
if (git status --porcelain) { throw 'Review local changes before updating' }
git pull --ff-only origin main
if ($LASTEXITCODE -ne 0) { throw 'Update failed' }
git log -1 --oneline
```

Check for inherited settings without displaying values. Use a fresh Windows PowerShell window from the normal account for the launcher. A name here means a value may override the standard deployment. Resolve surprises before proceeding.

```powershell
Get-ChildItem Env: | Where-Object {
    $_.Name -match '^(PHOENIX_|PHX_|CONTROL_PLANE_|HUB_|RISK_|CAPITAL_|PROFIT_|ANGEL_|COMPOSE_|TRADE_MODE|CLIENT_|MAC_ADDRESS|LIVE_PG_|EOD_|.*_EMA20_)'
} | Select-Object -ExpandProperty Name
Test-Path -LiteralPath '.\.env'
```

The reviewed checkout had no `.env` file. Do not create one to get past an error. If present, have the owner check why before deployment.

### Preserve the current images

For an existing running installation, this optional block gives the exact running images dated local names. It does not stop or start anything. Note both names. These tags are local to this Docker installation and can disappear if someone prunes images.

```powershell
$stamp = Get-Date -Format 'yyyyMMdd-HHmmss'
foreach ($part in @('backend','web')) {
    $id = docker inspect --format '{{.Image}}' "phoenix-v9-$part"
    if ($LASTEXITCODE -ne 0 -or $id -notmatch '^sha256:[0-9a-f]{64}$') { throw 'Missing image' }
    $tag = "phoenix:before-$stamp-$part"
    docker image tag $id $tag
    if ($LASTEXITCODE -ne 0) { throw 'Tag failed' }
    Write-Output $tag
}
```

### Database backup for the authorized database operator

Use the established backup process if one exists. The following example is for this PC's standard Windows PostgreSQL 18 installation, database `phoenix`, and an **existing private, encrypted backup folder outside the checkout**. Ask the database owner for an authorized backup role and folder. A database dump can contain broker credentials and customer data. Keep it out of source control and ordinary shared folders. Enter the database password only at the program's hidden prompt. If the database or port differs, have the owner adapt the command.

```powershell
$folder = Read-Host 'Full path to the approved secure backup folder'
if (-not (Test-Path -LiteralPath $folder -PathType Container)) { throw 'Folder missing' }
$role = Read-Host 'Approved database backup role'
$bin = 'C:\Program Files\PostgreSQL\18\bin'
$dump = Join-Path $folder ("phoenix-" + (Get-Date -Format 'yyyyMMdd-HHmmss') + ".dump")
if (Test-Path -LiteralPath $dump) { throw 'Choose a new backup file' }
& "$bin\pg_dump.exe" -h 127.0.0.1 -p 5432 -U $role -W -Fc -f $dump phoenix
if ($LASTEXITCODE -ne 0) { throw 'Backup failed' }
& "$bin\pg_restore.exe" --list $dump | Out-Null
if ($LASTEXITCODE -ne 0) { throw 'Backup directory check failed' }
Get-Item -LiteralPath $dump | Select-Object Name, Length, LastWriteTime
```

The listing checks the archive directory. A real recovery test restores into an isolated database with all trading workers disconnected. Have the database owner verify restore capability, role backups and the state-file backup. Never restore a dump directly over a running LIVE system.

## 5. Deploy the approved release

> **This section can enable real trading.** Complete section 4 first. Do not use it for a quick look, a SHADOW rehearsal, a password reset or a response to a single timeout.

### What changes if you use the launcher

| Item | What happens |
| --- | --- |
| Code and images | Builds `backend` and `nginx` from the local checkout. Docker can reuse layers. Updates `phoenix:latest` and `phoenix:web`. IDs may change. Existing versioned tags stay where they were. |
| Running services | Runs Compose `down --remove-orphans` for the selected project before building. The old containers and normally the project network are removed. The dashboard and automated supervision are unavailable during the gap. |
| Replacement | Uses `up -d --no-build --force-recreate`. New containers have new IDs and start times. The old process memory, connections and caches disappear. Broker login, subscriptions, reconciliation and startup checks run again. |
| Database | The Windows server and data remain. The migrator applies any missing SQL and checks recorded checksums. Preflight verifies schema and can create missing tables or indexes. A failed build or migration can leave the stack down. There is no automatic rollback. |
| Files and secrets | Re-reads the vault and account data, rewrites the five secret files **before** teardown, and remounts host state and logs. Old container logs may disappear. Preserve the log summary first. |
| Modes and strategy | Selects `docker-compose.live.single.yml` with `TRADE_MODE=LIVE` and `REQUIRE_LIVE_TRADE_MODE=true`. It does not independently convert a SHADOW broker account or subscription to LIVE. Confirm all modes in section 6. |
| Risk and positions | Persisted risk state, trade records and kill switches survive. A restart is not a daily reset, an order cancellation or an exit. Open broker orders can still fill during downtime. |
| Network and dashboard | The local dashboard remains `http://localhost` on `127.0.0.1:80`. The launcher attempts automatic local admin sign-in when started through the CMD file. You may need to refresh or sign in again. |

The script uses the current PowerShell environment, the user's vault, PostgreSQL and Compose defaults. The account's capital limits and daily loss limit come from approved settings. The script can accept existing environment overrides. It uses `host.docker.internal` for the Windows database from Docker and normally `127.0.0.1` for the Windows helper. The reviewed configuration uses local SSL preference `prefer` and a local startup exception. Do not reuse that exception for a network or cloud database.

The two short-lived database setup containers receive their database password through their process environment. Keep Docker access private. Avoid raw `docker inspect` output, rendered Compose configuration, raw admin responses, unfiltered logs and screenshots of the launch terminal. The backend and web service use mounted secret files.

### Choose one launch method

**Method A — recommended for this PC.** Open File Explorer, browse to `D:\0 AMP\Phoenix` and turn on **View → Show → File name extensions**. Double-click **start-docker-secretstore.cmd** once. The CMD file calls the PowerShell launcher. Enter the SecretStore password only if requested. It may skip the prompt on this PC. Keep the window open until the checks finish.

**Method B — the same click launcher from PowerShell.** Use this if extensions are hidden or you prefer a typed command. Do not also run Method A.

```powershell
Set-Location -LiteralPath 'D:\0 AMP\Phoenix'
.\start-docker-secretstore.cmd
```

**Method C — run the PowerShell launcher without automatic dashboard sign-in.** This opens the launcher in a separate PowerShell process so temporary variables do not stay in your working shell. Use this method only for the approved local script. A successful exit still requires the checks in section 6.

```powershell
Set-Location -LiteralPath 'D:\0 AMP\Phoenix'
powershell.exe -NoProfile -ExecutionPolicy Bypass -File '.\start-docker-secretstore.ps1'
if ($LASTEXITCODE -ne 0) { throw 'Deployment failed. Check the running services before retrying.' }
```

### Read the progress window

1. The launcher checks Docker, modules, vault values and PostgreSQL account details. A failure here may leave the old stack running. Check rather than assuming.
2. Phase 1 takes down the old stack. Phase 2 builds both images. Never start another launcher while these steps run.
3. Phase 3 starts `phoenix-v9-migrator`, `phoenix-v9-db-preflight`, `phoenix-v9-backend` and `phoenix-v9-web` in dependency order. The first two normally finish with `Exited (0)`. The others stay running.
4. Phase 4 checks backend health every 5 seconds with a 180-second budget for that phase. Phase 5 tries public `/readyz` up to eight times. The entire deployment can take longer. Waiting for the database can occur earlier.
5. Phases 6 and 7 show startup messages and container status. Investigate red errors or missing startup evidence. Phase 8 attempts to save a release report.
6. Look for `RESULT: ALL CHECKS PASSED`. The launcher can continue past some evidence-capture problems. Even a green `GO` banner needs independent checks. A failure banner can also appear **after the backend started**. Check the broker before assuming trading stopped.
7. Once finished, close the launcher window, particularly the click-launched PowerShell session that may retain secret variables. Use a fresh PowerShell window for checks. Keep Docker Desktop running.

## 6. Verify a LIVE start

Use these checks after deployment, after restarting Windows, and before relying on Phoenix for a new session. Keep the broker application available. These checks do not submit orders.

### Check the containers and both health endpoints

```powershell
Set-Location -LiteralPath 'D:\0 AMP\Phoenix'
docker ps -a --filter "name=phoenix-v9" --format "table {{.Names}}\t{{.Status}}\t{{.Image}}"
docker port phoenix-v9-web 80/tcp
Invoke-RestMethod -Uri 'http://localhost/health/summary' -TimeoutSec 10 |
    Select-Object ready, trade_mode, operating_mode, stream_worker_running
Invoke-RestMethod -Uri 'http://localhost/readyz' -TimeoutSec 10 |
    Select-Object ready, reason
```

Expect two healthy services, `127.0.0.1:80`, `LIVE`, `HUB_AUTHORITATIVE` and `ready=True`. The setup containers may be absent if cleaned up after a previous deployment. After a fresh launch, investigate either setup job exiting with a nonzero code.

### Read the detailed internal readiness report

The public address intentionally hides details. This command reads the backend directly and prints selected fields, even if the server replies with HTTP 503.

```powershell
$data = docker exec phoenix-v9-backend curl -sS --max-time 12 http://127.0.0.1:8080/readyz
if ($LASTEXITCODE -ne 0 -or -not $data) { throw 'No backend response' }
$health = $data | ConvertFrom-Json
$health | Select-Object ready, reason, startup_recovery_status, running_runner_count,
    failed_runner_count, position_authority_restored, startup_ownership_gap_detected,
    degraded_scope_count, position_sync_stale, orders_sync_stale,
    kill_switch_active_count, stream_worker_running, active_instrument_count | Format-List
$health.universe_health | Select-Object status, failure_kind, last_success_ts, last_failure_ts | Format-List
```

| Field | Expected for the reviewed single-account installation |
| --- | --- |
| `ready` and `startup_recovery_status` | `True` and `ok` |
| `running_runner_count` and `failed_runner_count` | 1 and 0 |
| `position_authority_restored` and `startup_ownership_gap_detected` | `True` and `False` |
| `degraded_scope_count` and `kill_switch_active_count` | Both 0 |
| `position_sync_stale` and `orders_sync_stale` | Both `False` |
| `stream_worker_running` and `active_instrument_count` | `True` and a positive count appropriate to the configured instruments |
| Universe health | `ok` with a recent successful update. The list of instruments can change during the day |

A blank field means unknown. Treat any unexpected value as a failed check until explained. A ready server can still have intermittent database problems or stale prices for a particular contract.

### Check the actual account, subscription and runner

A **runner** is the worker that communicates with the broker for an account. Copy this entire block, including the first and last lines, into PowerShell. It uses Python already installed inside the backend. It reads only local admin endpoints. It prints modes and counts without showing credentials. This check is specific to a single enabled account and single current subscription.

```powershell
@'
from datetime import datetime, timezone
from pathlib import Path
import requests
def get(path):
    headers = {"X-Admin-Key": Path("/run/secrets/admin_api_key").read_text(encoding="utf-8-sig").strip()}
    response = requests.get("http://127.0.0.1:8080/admin/" + path,
                            headers=headers, timeout=12, allow_redirects=False)
    if response.status_code != 200:
        raise SystemExit("Check failed on " + path + " HTTP " + str(response.status_code))
    return response.json()[path.replace("-", "_")]
now = datetime.now(timezone.utc)
accounts = [v for v in get("broker-accounts") if v["enabled"]]
subs = [v for v in get("subscriptions")
        if datetime.fromisoformat(v["start_at"]) <= now <= datetime.fromisoformat(v["end_at"])]
runners = get("runners")
print("Enabled account modes", [v["trading_mode"] for v in accounts])
print("Current subscription modes", [v["mode"] for v in subs])
print("Runner mode and running flag", [(v["runtime_mode"], v["is_running"]) for v in runners])
if len(accounts) != 1 or len(subs) != 1 or len(runners) != 1:
    raise SystemExit("STOP - unexpected count for this single-account setup")
a, s, r = accounts[0], subs[0], runners[0]
same = all(a[k] == s[k] == r[k] for k in ("tenant_id", "broker_account_id"))
if not (same and a["trading_mode"] == s["mode"] == r["runtime_mode"] == "LIVE" and r["is_running"]):
    raise SystemExit("STOP - investigate identity, mode or runner")
print("PASS - same account and active LIVE runner")
'@ | docker exec -i phoenix-v9-backend python -B -
if ($LASTEXITCODE -ne 0) { throw 'Mode check failed' }
```

Expect `PASS - same account and active LIVE runner`. If any line says SHADOW or PAPER, or the counts differ, stop. The global dashboard label cannot establish which account is trading. Do not toggle modes, clear ownership or change a subscription as a shortcut.

### Confirm the risk settings

```powershell
docker exec phoenix-v9-backend printenv TRADE_MODE REQUIRE_LIVE_TRADE_MODE
$names = @('RISK_MAX_DAILY_LOSS','RISK_INCLUDE_UNREALIZED_IN_DAILY_LOSS',
    'RISK_FAIL_CLOSED_ON_MISSING_PNL','PROFIT_DAILY_TARGET','PROFIT_LOCK_ENABLED',
    'PROFIT_LOCK_GIVEBACK_PCT','POSITION_TRAILING_LOCK_ENABLED',
    'POSITION_TRAILING_LOCK_TICK_ENABLED','POSITION_TRAILING_LOCK_FLOOR_INR',
    'POSITION_TRAILING_LOCK_GIVEBACK_PCT','ENABLE_EOD_EXIT','EOD_EXIT_TIME',
    'ORDER_ROUTER_ENFORCE_GLOBAL_KILL_SWITCH','POSITION_OWNERSHIP_ENABLED')
$vars = (docker inspect phoenix-v9-backend | ConvertFrom-Json)[0].Config.Env
$vars | Where-Object { ($_ -split '=',2)[0] -in $names }
Remove-Variable vars
```

Check the values against the operator-approved limits and the actual account in the dashboard. The reviewed deployment uses ₹10,000 daily loss including unrealized P&L, a ₹10,000 daily profit target, 10% giveback and a ₹500 per-position arming floor. The strategy configuration separately sets a ₹2,000 intraday drawdown. Look at the first matching lines below and compare them with the approved release. Do not change values to make a check pass.

```powershell
Select-String -LiteralPath '.\app\config\strategy_env.yaml' -Pattern 'max_intraday_drawdown|square_off_time' |
    Select-Object -First 12 LineNumber, Line
```

The account profit lock and the per-position trailing lock are separate. An enabled lock may be waiting for its arming threshold. On this installation the general end-of-day exit is set for 15:20 IST, excludes MCX, and strategies may close earlier. Verify actual broker positions at the end of the day. These checks do not guarantee a fill or a particular execution price.

### Check the release report

After a fresh deployment, look for a new report with the correct time **and** running image. A previous day's report cannot verify today's restart. These commands display selected fields only.

```powershell
$latest = Get-ChildItem -LiteralPath '.\docs\release-evidence' -Filter '*-evidence.json' |
    Sort-Object LastWriteTime -Descending | Select-Object -First 1
if (-not $latest) { throw 'No release evidence found' }
$report = Get-Content -LiteralPath $latest.FullName -Raw | ConvertFrom-Json
$image = docker inspect --format '{{.Image}}' phoenix-v9-backend
$latest | Select-Object Name, LastWriteTime
$report | Select-Object captured_at, commit_sha, image_id, all_checks_pass
Write-Output ('Running image matches report = ' + ($report.image_id -eq $image))
Remove-Variable report
```

If a report is missing, stale or failed, investigate first. To run the 18 checks again, use a fresh PowerShell window in the project folder with vault access. This writes a new local evidence file. It does not redeploy. The key stays in memory and is passed to the local script. Never substitute a key on the command line.

```powershell
Set-Location -LiteralPath 'D:\0 AMP\Phoenix'
try {
    $key = Get-Secret -Vault LocalStore -Name ADMIN_API_KEY -AsPlainText -ErrorAction Stop
    if (-not $key) { throw 'Admin key unavailable' }
    & '.\scripts\capture_release_evidence.ps1' -AdminKey $key -BaseUrl 'http://localhost'
    if ($LASTEXITCODE -ne 0) { throw 'Review failed release checks' }
} finally {
    Remove-Variable key -ErrorAction SilentlyContinue
}
```

Expect `RESULT: ALL CHECKS PASSED`. The report filename can contain a local clock time followed by `Z`. Use the time-zone offset in `captured_at` for incident timelines. Keep the full report private. Share only approved, redacted findings.

## 7. Daily operating routine

### Before the session

1. Confirm the correct Windows time, working internet, Docker Desktop and the PostgreSQL service. On a PC left running overnight, check today's errors even if the dashboard looks green.
2. Compare the broker's positions, open orders, fills and funds with Phoenix. Confirm the session date and daily P&L. A prior-day record in an audit log is normal. An unexplained prior-day balance driving today's risk controls needs investigation.
3. Run section 6. Review the startup markers and error counts in section 9. Check that the universe has rebuilt successfully since midnight and no repeated token error is continuing.
4. When the relevant market is active, compare the dashboard's latest price **and timestamp** for each enabled underlying with the broker. Compare again after 30–60 seconds. Check the same contract and expiry. An open WebSocket can still carry stale quotes. Outside active trading hours a quiet instrument alone is inconclusive.
5. If an overnight token error persists, plan a same-image restart using section 8 **only after** the maintenance checks. This launcher does not schedule a daily 7 AM restart.

### During the session

Keep the broker and dashboard available. Watch the opening minutes. Repeat the internal readiness check after 90–120 seconds and after any connection warning. The normal position and order polling intervals here are 90 seconds. The backend flags a missing successful sync or one older than twice its interval, normally 180 seconds. After an acknowledged order the runner can poll as frequently as every five seconds for twenty seconds, subject to broker cooldowns.

If a submission times out, check the broker order book before any further action. A timeout leaves the result uncertain. Never send a second order just because the dashboard did not update.

### At the end of the session

Verify all expected exits at the broker. Check pending triggers separately. Compare realized P&L and fees, confirm no unexpected open quantity, and retain the day's evidence. Report any discrepancy before another launch. Leaving Docker running overnight does not guarantee the broker session will remain valid.

## 8. Start, stop and restart the same version

> **Maintenance only.** These commands can interrupt supervision or start LIVE trading. Repeat section 4's broker and maintenance checks first. Run only the block that matches the current state. Leave positions and pending orders under authorized broker-side supervision.

### Both existing containers are stopped

Use this only for the same approved version with existing mounts, valid secret files and a running database. It does not rebuild, rewrite secrets or run migrations. If a named container does not exist, go to section 5.

```powershell
docker start phoenix-v9-backend
if ($LASTEXITCODE -ne 0) { throw 'Backend did not start' }
```

Wait for the internal readiness block in section 6 to succeed. It works before the web service starts. Then start the web service and repeat all of section 6.

```powershell
docker start phoenix-v9-web
```

### Restart a healthy installed version after a confirmed session problem

This restarts the backend process in the existing container. The dashboard may temporarily show HTTP 502. A restart does not pick up source-code changes, new image tags or new Compose settings.

```powershell
docker restart --time 30 phoenix-v9-backend
```

Check internal readiness and the broker again. If backend readiness passes but the dashboard alone still fails, test nginx, then restart only the web service if the configuration test passes.

```powershell
docker exec phoenix-v9-web nginx -t
if ($LASTEXITCODE -ne 0) { throw 'Web configuration failed' }
docker restart --time 15 phoenix-v9-web
```

### Stop for planned maintenance

After verifying flat and no pending orders, stop the backend first. Verify it stopped, then stop the web service. The containers remain available for a same-version start. Recheck the broker after stopping.

```powershell
docker stop --time 30 phoenix-v9-backend
if ($LASTEXITCODE -ne 0) { throw 'Confirm backend state before continuing' }
docker stop --time 15 phoenix-v9-web
docker ps -a --filter "name=phoenix-v9" --format "table {{.Names}}\t{{.Status}}"
```

**Paused is different.** Docker pause freezes the existing process in memory. Unpausing can resume old code and stale position data. Do not use pause as a kill switch. If a LIVE backend is paused, leave it frozen while the authorized operator verifies exposure and decides on a controlled replacement. Do not run the ordinary restart or launcher commands against a frozen backend without that review.

## 9. Find errors without printing private log contents

Run these from Windows PowerShell. Docker reads the retained logs of the **current** container, including earlier starts of that same container. A replacement removes the previous container's Docker history. File logs may still exist in `C:\ProgramData\phoenix\logs`. Log rotation can also shorten history. Record the start and end of the period you checked.

### Today's backend summary

This uses midnight in the Windows time zone. Confirm the clock is set to India time first. A timestamp ending in `Z` is UTC. Add 5 hours and 30 minutes for IST, rolling the date over when needed. These are matching **log lines**. Multiple lines can describe one failure.

```powershell
$since = (Get-Date).Date.ToString('yyyy-MM-ddTHH:mm:sszzz')
$lines = @(docker logs --timestamps --since $since phoenix-v9-backend 2>&1 |
    ForEach-Object { $_.ToString() })
$patterns = [ordered]@{
    QuoteAuth = 'AG8001|Invalid Token'
    UniverseFailures = 'Error building .*Quote fetch failed'
    PositionFetch = 'Failed to fetch broker positions'
    DatabaseRetries = 'Postgres connect attempt .*failed'
    ControlPlane = 'SUBSCRIPTION_WATCHDOG_ERROR|CONTROL_PLANE_NOT_READY'
    DashboardTimeout = 'BFF upstream timeout'
    StaleSelection = 'selector\.stale_state_detected'
    FeedStale = 'index_feed_stale|feed.*stale|stale.*tick'
    StreamStarted = 'WebSocket subscription complete'
    OrderBookOK = 'Order book response status=200'
    RiskErrors = 'PROFIT_SWEEP_ERROR|POSITION_TRAILING_LOCK_ERROR|EOD_EXIT_ERROR'
    ErrorLines = '\[(ERROR|CRITICAL)\]'
}
$summary = foreach ($item in $patterns.GetEnumerator()) {
    $found = @($lines -match $item.Value)
    $last = '-'
    if ($found.Count) { $last = ($found[-1] -split ' ')[0] }
    [pscustomobject]@{Category=$item.Key; Lines=$found.Count; LastUTC=$last}
}
$summary | Format-Table -AutoSize
Remove-Variable lines,found
```

For only the last 15 minutes, replace the first line of the block with `$since = '15m'`. To check only this startup, replace the first line with `$since = docker inspect --format '{{.State.StartedAt}}' phoenix-v9-backend`. Do not clear a warning just because the count is old. Check the last time it happened and look for a successful update afterwards.

### Today's dashboard response counts

```powershell
$since = (Get-Date).Date.ToString('yyyy-MM-ddTHH:mm:sszzz')
$webLines = @(docker logs --timestamps --since $since phoenix-v9-web 2>&1 |
    ForEach-Object { $_.ToString() })
$summary = foreach ($status in @(200,401,403,429,500,502,503,504)) {
    $found = @($webLines -match ('HTTP/[\d.]+" ' + $status + ' '))
    $last = '-'
    if ($found.Count) { $last = ($found[-1] -split ' ')[0] }
    [pscustomobject]@{HTTP=$status; Lines=$found.Count; LastUTC=$last}
}
$summary | Format-Table -AutoSize
Remove-Variable webLines,found
```

HTTP 200 generally means the request succeeded. A 401 can mean an expired dashboard login. A 502 means the proxy could not get a usable backend response. A 504 means it timed out. Repeated entries can appear for one event. Check the backend and database for the same time window.

### Last 15 minutes of readiness and protective events

This block prints only timestamps and known marker names. Empty output means none of these markers appeared in that window. For startup events older than 15 minutes, change `15m` to `2h` or use the exact start time.

```powershell
$markers = 'leader_lease\.acquired|startup\.profit_protection|startup\.runtime_ready|balance_sync\.first_success|startup\.outbox_evaluated|WebSocket subscription complete|SUBSCRIPTION_WATCHDOG_ERROR|CONTROL_PLANE_NOT_READY|PROFIT_SWEEP_ERROR|POSITION_TRAILING_LOCK_ERROR|EOD_EXIT_ERROR|AG8001|index_feed_stale'
docker logs --timestamps --since 15m phoenix-v9-backend 2>&1 |
    ForEach-Object {
        $line = $_.ToString()
        if ($line -match $markers) {
            Write-Output (($line -split ' ')[0] + ' ' + $Matches[0])
        }
    } | Select-Object -Last 40
```

The application also logs to files. List recent filenames and timestamps without printing their contents.

```powershell
Get-ChildItem -LiteralPath 'C:\ProgramData\phoenix\logs' -File |
    Sort-Object LastWriteTime -Descending |
    Select-Object -First 8 Name, LastWriteTime, Length
```

### Check the two database routes separately

The Windows helper and the Docker backend take different routes to the database. The following checks create no orders or database records. A successful TCP connection only proves that a listener answered. The read-only SQL query tests the backend's authenticated route.

```powershell
Get-Service -Name 'postgresql-x64-18' | Select-Object Name, Status
Test-NetConnection -ComputerName 127.0.0.1 -Port 5432 -InformationLevel Quiet
docker exec phoenix-v9-backend python -B -c "import socket; s=socket.create_connection(('host.docker.internal',5432),5); s.close(); print('Docker TCP connection passed')"
```

```powershell
@'
import logging, time
logging.disable(logging.CRITICAL)
try:
    from app.tenants.postgres_control_plane import _conn
    start = time.monotonic()
    with _conn() as db, db.cursor() as cur:
        cur.execute("SET TRANSACTION READ ONLY")
        cur.execute("SELECT current_date, current_time(0)")
        print("Database clock", *cur.fetchone())
        print("Connection and first query ms", round((time.monotonic()-start)*1000))
        cur.execute("SELECT count(*) FROM internal_position_records WHERE net_qty <> 0")
        print("Non-flat internal records", cur.fetchone()[0])
        cur.execute("SELECT count(*) FROM order_submission_outbox WHERE status NOT IN ('TERMINAL_FILL','TERMINAL_NON_FILL')")
        print("Unresolved submissions", cur.fetchone()[0])
except Exception as exc:
    raise SystemExit("Database check failed - " + type(exc).__name__) from None
'@ | docker exec -i phoenix-v9-backend docker-entrypoint.sh python -B -
```

For planned flat maintenance both counts should be zero. Nonzero counts can be legitimate during trading. Verify every discrepancy with the broker. A single quick query cannot rule out intermittent timeouts. Repeat after a warning and record the result and time. Avoid continuous rapid polling.

### Check whether index candles are advancing

A candle records prices over a time interval. This optional check reads completed 30-second candles for the two indices on this PC. During trading, run it twice, 45–60 seconds apart. The end time for each active index should move towards the database clock. At the opening bell, allow time for the first candle to complete and be saved.

```powershell
@'
import logging
logging.disable(logging.CRITICAL)
try:
    from app.tenants.postgres_control_plane import _conn
    with _conn() as db, db.cursor() as cur:
        cur.execute("SET TRANSACTION READ ONLY")
        cur.execute("SET LOCAL statement_timeout='3500ms'")
        for label in ("NIFTY_IDX", "BANKNIFTY_IDX"):
            cur.execute("""SELECT now() AT TIME ZONE 'Asia/Kolkata',
                                  ts_end AT TIME ZONE 'Asia/Kolkata'
                           FROM indicator_bars
                           WHERE label=%s AND ts_start>=CURRENT_DATE
                             AND ts_end<=now() AND timeframe_seconds=30
                           ORDER BY ts_start DESC LIMIT 1""", (label,))
            row = cur.fetchone()
            if row:
                print(label, "database time", row[0], "latest candle end", row[1])
            else:
                print(label, "no completed 30-second candle found today")
except Exception as exc:
    raise SystemExit("Candle check failed - " + type(exc).__name__) from None
'@ | docker exec -i phoenix-v9-backend docker-entrypoint.sh python -B -
```

A blank result before trading starts can be normal. If timestamps stay stuck while broker quotes move, check the live feed and database separately. A delayed database write can make saved candles appear stale even when quotes are arriving.

### Check system resources and the web server

```powershell
docker stats --no-stream --format "table {{.Name}}\t{{.CPUPerc}}\t{{.MemUsage}}"
docker system df
docker exec phoenix-v9-web nginx -t
Get-NetTCPConnection -LocalPort 80 -State Listen -ErrorAction SilentlyContinue |
    Select-Object LocalAddress, LocalPort, OwningProcess
```

An existing Docker listener on port 80 is expected when Phoenix is running. If another process owns the port, identify it with the machine administrator. Do not kill a process by guessing its name.

## 10. Troubleshooting by symptom

Use the smallest relevant check first. If an open position, pending order or uncertain fill exists, reconcile with the broker before any action that stops or replaces software.

| What you see | What to check and do |
| --- | --- |
| Docker command missing or cannot connect to engine | Start Docker Desktop, wait for Linux engine readiness, then repeat section 2. Confirm the local Windows Docker context. Do not operate on a remote context. |
| Script window closes or PowerShell blocks a file | Run Method B from an already open PowerShell window. Use the approved launcher. Do not weaken machine-wide execution policy. |
| Python missing or psycopg import error | Check `Get-Command python` and the driver test in section 2. Install the pinned driver for that interpreter. |
| SecretStore locked, missing secret or access denied | Check the operator's Windows user, vault registration, unlock and presence checks in section 3. Preserve existing files. A different Windows user can have an entirely different store. |
| PostgreSQL service stopped | Coordinate with the database owner. If the standard local database is intentionally available and you are authorized, start its service with the command below. Never restart a running production database to diagnose one timeout. |
| PostgreSQL connection timeout or network unreachable | Run both route checks in section 9. Check Windows sleep, Docker networking, firewall, VPN, PostgreSQL listener and connection limits with the owner. An IPv4 timeout followed by an unreachable IPv6 fallback can describe a single failed attempt. Do not disable the firewall, widen access or relax SSL to silence it. |
| Login rejected by PostgreSQL | Verify the database name, role, stored password and access rules privately. A working port does not prove the login works. |
| Missing capital limits, daily loss or broker fields | Have the account owner verify account-specific PostgreSQL metadata and broker network fields. Never copy another account's values or invent generic risk limits. |
| Migrator or db-preflight stuck, failed or absent after new launch | Inspect job status below. Verify PostgreSQL reachability. Ask the database owner to inspect migration history, checksums and permissions. Do not edit applied SQL, clear migration history or bypass the job. |
| Build fails or disk is full | Check `docker system df`, drive space, internet access and the failing build stage. Phase 1 may already have removed the stack. Preserve rollback images and escalate if space is insufficient. |
| Dashboard won't open | Confirm `http://localhost`, port 80 and both containers. Run the direct backend readiness check. With a healthy backend, check nginx configuration and the web service separately. |
| HTTP 401 on the dashboard | Open a new local session with `.\open-local-dashboard.cmd`. Repeated 401 after successful sign-in needs investigation. This is different from Angel quote error `AG8001`. |
| HTTP 502, 503 or 504 | During a restart the backend may still be starting. Recheck directly. For 503 read `reason`. For repeated 504 on health or strategies, correlate PostgreSQL and dashboard timeouts. Repeated launches can prolong an outage. |
| `AG8001`, `Invalid Token`, instrument count collapses | The quote session may have expired overnight even when the account runner is connected. Check the last successful universe refresh and broker status. If failures continue and maintenance is safe, use section 8 once and verify a new universe. Report a recurrence for a code fix. |
| Position endpoint blocked, HTML, empty response or cached snapshot | Compare broker positions independently. A response marked HTTP 200 can still be an error page. Wait for a new, successful position sync. Cached data cannot prove that a position is flat. |
| `position_sync_stale` or `orders_sync_stale` | Treat broker state as uncertain. Check last successful updates, broker access, rate limits and database health. Recheck both flags after a normal poll. Do not resubmit or cancel blindly. |
| `selector.stale_state_detected` | Verify whether Phoenix discarded a previous day's selection during historical replay. Check current data and selection separately. This message alone does not establish that current broker positions are stale. |
| Stream running but prices frozen | Confirm trading hours for the specific instrument, exchange and expiry. Compare timestamps with the broker. Check subscription, universe updates and feed-stale events. Keep new trading suspended if live data is unverified. |
| Historical candles return HTTP 403 or 429 | Allow the broker cooldown. Check whether the response was an authorization problem or an explicit rate limit. The cache retains successful indices. Use the optional authorized refresh below only for missing history. |
| `SUBSCRIPTION_WATCHDOG_ERROR` or `CONTROL_PLANE_NOT_READY` | Verify PostgreSQL and the active account, subscription and runner. Look for a subsequent successful reconciliation. A healthy web page alone is insufficient. |
| Wrong mode, no runner or multiple runners | Check each mode in section 6. Have the account owner reconcile the active subscription, account and leader. Do not launch another copy or toggle SHADOW to LIVE to force a fix. |
| Kill switch active, degraded scopes or ownership gap | Stop the release decision. Reconcile broker exposure, order history and risk state with an authorized operator. Use the linked recovery procedures below. |
| Profit, entry price, owner or trailing peak looks wrong | Compare the original fills, quantities, charges and strategy ownership with the broker. Preserve evidence. Do not clear peaks or rerun incident-specific repair tools. |
| Green deployment banner but missing or failed evidence | Recheck the current image, internal readiness and live modes, then rerun the evidence check. A dashboard login cannot substitute for these checks. |

### Start a confirmed stopped Windows database service

Only the authorized database administrator should run this, in an elevated PowerShell window, when the standard PostgreSQL 18 service is stopped and intended to run. Then return to the normal operator account.

```powershell
Start-Service -Name 'postgresql-x64-18'
Get-Service -Name 'postgresql-x64-18'
```

### Check setup job results without displaying their environment

Run only if those jobs are listed in `docker ps -a`. Single-run jobs can be missing after cleanup.

```powershell
docker inspect --format '{{.Name}} {{.State.Status}} exit={{.State.ExitCode}}' phoenix-v9-migrator phoenix-v9-db-preflight
```

### Optional operator action for incomplete historical levels

This sends an authenticated request to refresh Phoenix's history cache and records an audit event. It can affect data used by strategies. Use only with approval and after the broker cooldown. It does not submit an order. Do not repeat in a tight loop.

```powershell
@'
from pathlib import Path
import requests
key = Path("/run/secrets/admin_api_key").read_text(encoding="utf-8-sig").strip()
reply = requests.post("http://127.0.0.1:8080/admin/daily-levels/refresh",
                      headers={"X-Admin-Key": key}, timeout=45, allow_redirects=False)
print("History refresh HTTP", reply.status_code)
if reply.status_code == 200:
    print("Cache result", reply.json().get("status"))
'@ | docker exec -i phoenix-v9-backend python -B -
```

Expect HTTP 200 and `ok`. A `skipped` result needs another look at missing data or stream initialization. The following command shows only labels loaded since this start. Compare against the configured universe.

```powershell
$start = docker inspect --format '{{.State.StartedAt}}' phoenix-v9-backend
docker logs --since $start phoenix-v9-backend 2>&1 |
    ForEach-Object {
        if ($_.ToString() -match 'Loaded daily levels for ([A-Z_0-9]+):') { $Matches[1] }
    } | Sort-Object -Unique
```

## 11. Recover a failed release and escalate safely

### First establish what is still running

1. Check the broker first. Note the last fill, open quantities, pending orders and exact time. Keep any active exposure under authorized supervision. Preserve evidence privately.
2. Use sections 1, 6 and 9. If failure occurred before shutdown, the previous worker may still be running. If it occurred during build, there may be no worker. If readiness or evidence failed late, the replacement may already be LIVE.
3. Decide with the owner whether the problem is code, broker access, credentials, host resources, database reachability or schema. Rolling back application code cannot restore a broker session or undo database changes.
4. Resolve the cause and rerun the approved launcher once when safe. Never start a second copy, clear a risk file, run a general Docker cleanup, delete volumes or drop database tables as troubleshooting.
5. If a previous release is required, follow the controlled procedure below. Do not guess a version. The owner must confirm database and configuration compatibility, including any newer migrations.

### Prepare an older approved version without overwriting the working folder

This example prepares source code only. The original checkout stays intact. Use a known-good **40-character Git commit ID** from the approved release record. Keep the new path outside the original checkout.

```powershell
Set-Location -LiteralPath 'D:\0 AMP\Phoenix'
$approved = Read-Host 'Approved full Git commit ID'
if ($approved -notmatch '^[a-fA-F0-9]{40}$') { throw 'Expected a full commit ID' }
git show --no-patch --format='%H %s' $approved
if ($LASTEXITCODE -ne 0) { throw 'Commit unavailable. Stop for review.' }
$recovery = 'D:\0 AMP\Phoenix-recovery-' + (Get-Date -Format 'yyyyMMdd-HHmmss')
git worktree add --detach $recovery $approved
if ($LASTEXITCODE -ne 0) { throw 'Could not prepare recovery folder' }
Set-Location -LiteralPath $recovery
git status --short --branch
Get-Item -LiteralPath '.\start-docker-secretstore.cmd','.\docker-compose.live.single.yml'
```

Have the release owner confirm the displayed commit, approved database migration plan, secret paths and **same Compose project**. A new checkout can have different file line endings, script behavior or dependencies. This is a source rebuild and may produce a different image digest. An exact-image rollback requires the retained images and an approved procedure that avoids rebuilding. The normal launcher rebuilds even if tags were restored.

Only after the original worker is confirmed offline, the broker is flat with no pending orders, and the release owner approves the recovery folder, run the launcher **from that folder**. Do not switch back to the original folder until verification is finished.

```powershell
Get-Location
git log -1 --oneline
```

Stop here and check the printed path and commit. The next line can start real orders.

```powershell
.\start-docker-secretstore.cmd
```

Repeat section 6 using the recovery checkout as the working directory, then verify the broker and current market data. Preserve the recovery folder while the deployment uses it. Resume routine updates in the original checkout after recovery.

### What to send the person helping you

Send the local time and time zone, which step failed, container names and statuses, code revision, last successful sync, redacted error categories and counts, whether the broker is flat, and whether any order is pending. Omit credentials, secret files, account identifiers, screenshots with order details, one-time sign-in links and raw error payloads.

Keep these references handy for the authorized operator.

- [Docker Desktop LIVE deployment](runbooks/docker_desktop_live_deployment.md)
- [Release checks and evidence](runbooks/release_evidence.md)
- [Dashboard kill switch](runbooks/dashboard-kill-switch.md)
- [Position authority recovery](runbooks/position_authority_recovery.md)
- [Incident 405 recovery record](runbooks/incident-405-recovery.md) describes a completed repair for a specific session. Do not use it as a reset tool.
- [Launcher source](../start-docker-secretstore.ps1) and [LIVE Compose file](../docker-compose.live.single.yml)

## 12. Reference for this PC on 18 December 2026

This comparison describes the PC at the time of review. Future code, vault settings, account details, network identity, local changes or database updates can change the result.

| Checked item | Result before any redeployment |
| --- | --- |
| Project and code | `phoenix-live`, Git revision `97fab2d`. All 237 tracked application files checked matched the running backend. |
| Running images | Backend `245ab719c6ce`, web `dfc57e8ce1a8`. Both were healthy. |
| Proposed launcher inputs | 162 backend environment entries compared, zero differences. All five secret inputs matched their mounted files. Both state and log paths matched. No secret values printed. |
| Database migrations | 28 local SQL files, 28 matching recorded checksums. No pending migration identified. The launcher still runs both setup jobs. |
| Existing services | Two long-running containers. A full launch normally also leaves two completed setup jobs. |
| What a new launch would change | Interruption, replacement containers, new processes, broker sessions and fresh reconciliation. The default tags are rebuilt and image IDs may change. No settings change was identified in the comparison. |

### What the morning logs demonstrate

- **00:00–08:18 IST.** The account runner reported a successful login at 00:00:04. Separately, 84 broker position-fetch warnings occurred. The stream's quote requests repeatedly returned `AG8001 Invalid Token`. There were 576 failed instrument builds across 96 refresh cycles for six underlyings. Some refreshes produced just one instrument. The last such failure was at 08:17:42.
- **08:21–08:22.** The old WebSocket disconnected at 08:21:09. The backend started at 08:21:12, recovered at 08:21:29 and built 113 instruments at 08:21:30. The WebSocket subscribed at 08:22:04. Two stale-selection messages referred to earlier dates and invalidated old strategy selections.
- **08:12–08:53.** PostgreSQL connection attempts timed out on the preferred path and the fallback reported an unreachable network. This period overlapped dashboard 504 responses and subscription checks failing. These symptoms continued after the restart. The underlying network cause remains unconfirmed.
- **09:12 checkpoint.** The latest control-plane warning in this sample was 08:52:41. Readiness, account, subscription and runner checks passed. Position and order sync were current. Earlier warnings remained in the same container logs.
- **09:16–09:18.** Two more selector messages discarded 17 December state for BANKNIFTY and NIFTY. The 09:18:05 refresh built 113 instruments. At 09:18:10 and 09:18:43, the latest saved candles for both indices advanced from 09:18:00 to 09:18:30. Both checks returned ready with current broker sync. This sample covers those two indices only.

Through 09:18:24, the logs contained 90 PostgreSQL connection warnings, 62 of them after restart. The web access log recorded 98 HTTP 504 lines, 10 HTTP 502 lines during startup and 48 earlier 401 lines. The 504 responses affected the dashboard summary and strategies requests. These counts include repeated log lines. They do not count broker orders.

The quote code raises a generic error after three attempts. The surrounding authentication check looks for the broker error text. This can hide the original token rejection and prevent the stream from requesting a fresh login. A restart can refresh the session. It does not resolve that code path or guarantee stable database connectivity.

### Keep this short checklist by the PC

- Before launching, verify authorization, the broker's actual positions and pending orders, the correct folder and release, a working database and recoverable backups.
- Launch once. Wait for both long-running containers and successful setup jobs.
- Confirm the report belongs to this image, all 18 checks pass and the account, subscription and runner agree.
- Check actual market prices and timestamps when the market is active. Recheck synchronization and logs after startup.
- If anything conflicts, avoid new orders, preserve the evidence, and contact the authorized operator.
