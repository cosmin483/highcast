# Highcast installer for Windows.
# Installs Python, Git and PostgreSQL if needed (reusing an existing PostgreSQL 17, e.g. from
# LopyMarket), downloads the app to C:\Highcast, and registers the worker and the dashboard to
# start automatically every time the PC boots. Run it again any time to update.
#
# Run in PowerShell *as Administrator*:
#   irm https://raw.githubusercontent.com/cosmin483/highcast/main/scripts/install-windows.ps1 | iex

$ErrorActionPreference = 'Stop'
$Repo = 'https://github.com/cosmin483/highcast.git'
$Dir = 'C:\Highcast'
$Port = 3001

function Step($msg) { Write-Host "`n==> $msg" -ForegroundColor Cyan }
function Refresh-Path {
  $env:Path = [Environment]::GetEnvironmentVariable('Path', 'Machine') + ';' + [Environment]::GetEnvironmentVariable('Path', 'User')
}
function Find-Python {
  foreach ($p in @("$env:ProgramFiles\Python313\python.exe", "$env:ProgramFiles\Python312\python.exe", "$env:ProgramFiles\Python311\python.exe")) {
    if (Test-Path $p) { return $p }
  }
  return $null
}

$admin = ([Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()).IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
if (-not $admin) {
  Write-Host 'Please run PowerShell as Administrator (right-click PowerShell > Run as administrator) and try again.' -ForegroundColor Red
  return
}

# ---- 1. Python and Git ---------------------------------------------------------------
Step 'Checking Python and Git'
Refresh-Path
$python = Find-Python
if (-not $python) {
  Write-Host 'Installing Python 3.12 (for all users)...'
  winget install --id Python.Python.3.12 -e --scope machine --accept-source-agreements --accept-package-agreements --silent `
    --override '/quiet InstallAllUsers=1 PrependPath=1 Include_test=0'
  $python = Find-Python
  if (-not $python) { throw 'Python did not install. Scroll up for the installer error.' }
}
if (-not (Get-Command git -ErrorAction SilentlyContinue)) {
  Write-Host 'Installing Git...'
  winget install --id Git.Git -e --scope machine --accept-source-agreements --accept-package-agreements --silent
  Refresh-Path
}
Write-Host "Python: $(& $python --version) at $python"

# ---- 2. Download or update the app ------------------------------------------------------
Step "Getting the app into $Dir"
Stop-ScheduledTask -TaskName 'Highcast Worker' -ErrorAction SilentlyContinue
Stop-ScheduledTask -TaskName 'Highcast Dashboard' -ErrorAction SilentlyContinue
Get-CimInstance Win32_Process -Filter "Name='python.exe'" |
  Where-Object { $_.CommandLine -like '*Highcast*' } |
  ForEach-Object { Invoke-CimMethod -InputObject $_ -MethodName Terminate | Out-Null }
if (Test-Path "$Dir\.git") { git -C $Dir pull --ff-only } else { git clone $Repo $Dir }
Set-Location $Dir

# ---- 3. Database ----------------------------------------------------------------------------
$envFile = "$Dir\.env"
$envVars = [ordered]@{}
if (Test-Path $envFile) {
  foreach ($line in Get-Content $envFile) { if ($line -match '^\s*([A-Z_]+)=(.*)$') { $envVars[$matches[1]] = $matches[2] } }
}

if (-not $envVars.Contains('DATABASE_URL')) {
  Step 'Setting up the database'
  $pgBin = 'C:\Program Files\PostgreSQL\17\bin'
  $service = Get-Service -Name 'postgresql-x64-17' -ErrorAction SilentlyContinue
  $pgPass = $null
  foreach ($f in @("$Dir\.pgpass.txt", 'C:\LopyMarket\.pgpass.txt')) {
    if (-not $pgPass -and (Test-Path $f)) {
      $pgPass = ((Get-Content $f) -match '^Password: ' -replace '^Password: ', '').Trim()
    }
  }
  if (-not $service) {
    $chars = [char[]]'abcdefghijkmnpqrstuvwxyzABCDEFGHJKLMNPQRSTUVWXYZ23456789'
    $pgPass = -join (1..24 | ForEach-Object { $chars | Get-Random })
    Write-Host 'Installing PostgreSQL 17 (a few minutes)...'
    winget install --id PostgreSQL.PostgreSQL.17 -e --scope machine --accept-source-agreements --accept-package-agreements --silent `
      --override "--mode unattended --unattendedmodeui none --superpassword $pgPass --serverport 5432 --enable-components server,commandlinetools"
    $service = Get-Service -Name 'postgresql-x64-17' -ErrorAction SilentlyContinue
    if (-not $service) { throw 'PostgreSQL did not install. Scroll up for the installer error.' }
  } elseif (-not $pgPass) {
    $pgPass = Read-Host 'PostgreSQL is already installed. Enter the password of its "postgres" user'
  }
  Set-Content -Path "$Dir\.pgpass.txt" -Value "PostgreSQL admin user: postgres`r`nPassword: $pgPass" -Encoding ascii
  icacls "$Dir\.pgpass.txt" /inheritance:r /grant:r 'Administrators:F' 'SYSTEM:F' | Out-Null
  Set-Service -Name $service.Name -StartupType Automatic
  if ((Get-Service -Name $service.Name).Status -ne 'Running') { Start-Service -Name $service.Name }
  $env:PGPASSWORD = $pgPass
  $exists = & "$pgBin\psql.exe" -h localhost -U postgres -tAc "SELECT 1 FROM pg_database WHERE datname='highcast'"
  if ($exists -ne '1') { & "$pgBin\psql.exe" -h localhost -U postgres -c 'CREATE DATABASE highcast' | Out-Null }
  Remove-Item Env:PGPASSWORD
  $envVars['DATABASE_URL'] = "postgresql://postgres:$pgPass@localhost:5432/highcast"
}
if (-not $envVars.Contains('DASHBOARD_PASSWORD')) {
  $pw = (Read-Host 'Dashboard password (leave empty for none)').Trim()
  if ($pw) { $envVars['DASHBOARD_PASSWORD'] = $pw }
}
$envVars['PORT'] = "$Port"
if (Test-Path $envFile) { icacls $envFile /reset | Out-Null }
Set-Content -Path $envFile -Value ($envVars.GetEnumerator() | ForEach-Object { "$($_.Key)=$($_.Value)" }) -Encoding ascii
icacls $envFile /inheritance:r /grant:r 'Administrators:F' 'SYSTEM:F' | Out-Null

# ---- 4. Python environment ---------------------------------------------------------------------
Step 'Installing Python packages (a few minutes the first time)'
if (-not (Test-Path "$Dir\.venv\Scripts\python.exe")) { & $python -m venv "$Dir\.venv" }
$venvPy = "$Dir\.venv\Scripts\python.exe"
& $venvPy -m pip install --upgrade pip --quiet
& $venvPy -m pip install -r "$Dir\requirements.txt" --quiet
if ($LASTEXITCODE -ne 0) { throw 'Installing Python packages failed' }

# ---- 5. Launchers that restart the app if it ever stops ---------------------------------------
New-Item -ItemType Directory -Force -Path "$Dir\logs" | Out-Null
foreach ($svc in @(@{ Name = 'worker'; Cmd = 'worker' }, @{ Name = 'dashboard'; Cmd = 'serve' })) {
  $log = "logs\$($svc.Name).log"
  $content = @"
@echo off
cd /d $Dir
set PYTHONUNBUFFERED=1
set PYTHONIOENCODING=utf-8
:loop
for %%F in ($log) do if %%~zF GTR 52428800 move /y $log logs\$($svc.Name).old.log >nul
echo [%date% %time%] starting $($svc.Name)>> $log
"$venvPy" -m highcast $($svc.Cmd) >> $log 2>&1
echo [%date% %time%] $($svc.Name) stopped, restarting in 15s>> $log
timeout /t 15 /nobreak >nul
goto loop
"@
  Set-Content -Path "$Dir\run-$($svc.Name).cmd" -Value $content -Encoding ascii
}

# ---- 6. Start on boot ---------------------------------------------------------------------------
Step 'Registering start-on-boot tasks'
$settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -StartWhenAvailable `
  -ExecutionTimeLimit ([TimeSpan]::Zero) -RestartCount 999 -RestartInterval (New-TimeSpan -Minutes 1) -MultipleInstances IgnoreNew
$principal = New-ScheduledTaskPrincipal -UserId 'SYSTEM' -LogonType ServiceAccount -RunLevel Highest
$trigger = New-ScheduledTaskTrigger -AtStartup
foreach ($t in @(@{ Name = 'Highcast Worker'; Cmd = 'run-worker.cmd' }, @{ Name = 'Highcast Dashboard'; Cmd = 'run-dashboard.cmd' })) {
  $action = New-ScheduledTaskAction -Execute 'cmd.exe' -Argument "/c `"$Dir\$($t.Cmd)`"" -WorkingDirectory $Dir
  Register-ScheduledTask -TaskName $t.Name -Action $action -Trigger $trigger -Principal $principal -Settings $settings -Force | Out-Null
  Start-ScheduledTask -TaskName $t.Name
}
if (-not (Get-NetFirewallRule -DisplayName 'Highcast Dashboard' -ErrorAction SilentlyContinue)) {
  New-NetFirewallRule -DisplayName 'Highcast Dashboard' -Direction Inbound -Protocol TCP -LocalPort $Port -Action Allow -Profile Private | Out-Null
}

# ---- 7. Check -----------------------------------------------------------------------------------------
Step 'Checking'
Start-Sleep -Seconds 20
$ip = (Get-NetIPAddress -AddressFamily IPv4 | Where-Object { $_.PrefixOrigin -eq 'Dhcp' } | Select-Object -First 1).IPAddress
Write-Host "`nLast worker log lines:" -ForegroundColor Cyan
Get-Content "$Dir\logs\worker.log" -Tail 8 -ErrorAction SilentlyContinue
Write-Host "`nDone." -ForegroundColor Green
Write-Host "  Dashboard on this PC:         http://localhost:$Port"
if ($ip) { Write-Host "  From your phone (home wifi):  http://${ip}:$Port" }
Write-Host "  Logs:                         $Dir\logs"
Write-Host '  The first start downloads about two years of history and trains the model: allow 20-40 minutes.'
Write-Host '  Update later:                 run the same install command again'
