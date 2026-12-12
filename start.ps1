# Start script for PowerShell/Windows

[CmdletBinding()]
param(
    [string]$HostAddress = $(if ($env:EEG_HOST) { $env:EEG_HOST } else { "0.0.0.0" }),
    [int]$Port = $(if ($env:EEG_PORT) { [int]$env:EEG_PORT } else { 8000 }),
    [string]$VrLaunchBaseUrl = "",
    [switch]$OpenFirewall,
    [switch]$NoReload,
    [switch]$SkipDependencyInstall,
    # Main test mode (docs/operator/main-test-mode.md): real Main in main_test_root\, labelled.
    [switch]$MainTestMode,
    # pm224: technical-validation mode (TV campaigns), and the preregistration freeze press.
    [switch]$TvMode,
    [switch]$AllowFreeze
)

$ErrorActionPreference = "Stop"

$ProjectRoot = Split-Path -Parent $MyInvocation.MyCommand.Path
Set-Location $ProjectRoot
$env:EEG_HOST = $HostAddress
$env:EEG_PORT = "$Port"
$env:EEG_BACKEND_WORKERS = "1"
# The switch is chosen here, on the command line, and nowhere else.
$env:EEG_MAIN_TEST_MODE = $(if ($MainTestMode) { "1" } else { "0" })
$env:EEG_TV_MODE = $(if ($TvMode) { "1" } else { "0" })
$env:EEG_ALLOW_FREEZE = $(if ($AllowFreeze) { "1" } else { "0" })

. (Join-Path $ProjectRoot "scripts\startup_port_guard.ps1")
try {
    Invoke-EegResourcePreflight `
        -ProjectRoot $ProjectRoot `
        -HostAddress $HostAddress `
        -Port $Port `
        -ComPort "COM3" | Out-Null
}
catch {
    Write-Host $_.Exception.Message -ForegroundColor Red
    exit 1
}

# Older launchers populated this process-level variable automatically. PowerShell
# keeps environment changes after a script stops, so clear that potentially stale
# address unless this invocation received a deliberate override.
Remove-Item Env:VR_LAUNCH_BASE_URL -ErrorAction SilentlyContinue
if ($VrLaunchBaseUrl) {
    $env:VR_LAUNCH_BASE_URL = $VrLaunchBaseUrl.TrimEnd("/")
}

if ($OpenFirewall -and $HostAddress -in @("127.0.0.1", "localhost", "::1")) {
    Write-Host "-OpenFirewall cannot be combined with a loopback-only HostAddress." -ForegroundColor Red
    exit 1
}

$MatplotlibCacheDir = Join-Path $ProjectRoot ".matplotlib-cache"
New-Item -ItemType Directory -Force -Path $MatplotlibCacheDir | Out-Null
$env:MPLCONFIGDIR = $MatplotlibCacheDir

function Add-ToPathForProcess {
    param([string]$PathToAdd)

    if ($env:PATH.Split([System.IO.Path]::PathSeparator) -notcontains $PathToAdd) {
        $env:PATH = "$PathToAdd$([System.IO.Path]::PathSeparator)$env:PATH"
    }
}

function Get-DefaultIPv4Address {
    try {
        $route = Get-NetRoute -DestinationPrefix "0.0.0.0/0" -ErrorAction Stop |
            Sort-Object RouteMetric, InterfaceMetric |
            Select-Object -First 1

        if ($route) {
            $ip = Get-NetIPAddress -AddressFamily IPv4 -InterfaceIndex $route.InterfaceIndex -ErrorAction Stop |
                Where-Object { $_.IPAddress -ne "127.0.0.1" -and $_.IPAddress -notlike "169.254.*" } |
                Select-Object -First 1 -ExpandProperty IPAddress

            if ($ip) {
                return $ip
            }
        }
    }
    catch {
        # Fall through to the .NET interface scan below.
    }

    try {
        $candidates = foreach ($adapter in [System.Net.NetworkInformation.NetworkInterface]::GetAllNetworkInterfaces()) {
            if ($adapter.OperationalStatus -ne [System.Net.NetworkInformation.OperationalStatus]::Up) {
                continue
            }
            $properties = $adapter.GetIPProperties()
            $hasGateway = @($properties.GatewayAddresses).Count -gt 0
            foreach ($unicast in $properties.UnicastAddresses) {
                $address = $unicast.Address
                if (
                    $address.AddressFamily -eq [System.Net.Sockets.AddressFamily]::InterNetwork -and
                    $address.IPAddressToString -ne "127.0.0.1" -and
                    $address.IPAddressToString -notlike "169.254.*"
                ) {
                    [PSCustomObject]@{
                        IPAddress = $address.IPAddressToString
                        HasGateway = $hasGateway
                    }
                }
            }
        }

        $candidate = $candidates |
            Sort-Object @{ Expression = "HasGateway"; Descending = $true } |
            Select-Object -First 1
        if ($candidate) {
            return $candidate.IPAddress
        }
    }
    catch {
        # Fall through to the broad Get-NetIPAddress scan below.
    }

    try {
        $ip = Get-NetIPAddress -AddressFamily IPv4 -ErrorAction Stop |
            Where-Object { $_.IPAddress -ne "127.0.0.1" -and $_.IPAddress -notlike "169.254.*" } |
            Select-Object -First 1 -ExpandProperty IPAddress

        if ($ip) {
            return $ip
        }
    }
    catch {
        # Fall through to localhost.
    }

    return "127.0.0.1"
}

function Enable-PrivateNetworkFirewallRule {
    param([int]$ListenPort)

    $ruleName = "EEG-VR EMI LAN (TCP $ListenPort)"
    $identity = [Security.Principal.WindowsIdentity]::GetCurrent()
    $principal = [Security.Principal.WindowsPrincipal]::new($identity)
    $isAdministrator = $principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)

    if (-not $isAdministrator) {
        Write-Host "Cannot create the Windows Firewall rule without an elevated PowerShell session." -ForegroundColor Red
        Write-Host "Open PowerShell as Administrator and rerun: .\start.ps1 -OpenFirewall -Port $ListenPort"
        exit 1
    }

    $existing = Get-NetFirewallRule -DisplayName $ruleName -ErrorAction SilentlyContinue
    if (-not $existing) {
        New-NetFirewallRule `
            -DisplayName $ruleName `
            -Direction Inbound `
            -Action Allow `
            -Protocol TCP `
            -LocalPort $ListenPort `
            -Profile Private | Out-Null
        Write-Host "Windows Firewall: allowed TCP $ListenPort on Private networks." -ForegroundColor Green
    }
    else {
        $existing | Set-NetFirewallRule -Enabled True -Profile Private -Action Allow | Out-Null
        Write-Host "Windows Firewall: Private-network rule already exists for TCP $ListenPort." -ForegroundColor Green
    }
}

function Ensure-Adb {
    if ($env:EEG_SKIP_ADB_INSTALL -in @("1", "true", "TRUE", "yes", "YES")) {
        Write-Host "Skipping ADB auto-install because EEG_SKIP_ADB_INSTALL is set."
        return
    }

    $adbCommand = Get-Command "adb" -ErrorAction SilentlyContinue
    if ($adbCommand) {
        Write-Host "ADB:          $($adbCommand.Source)"
        return
    }

    $platformToolsRoot = Join-Path $ProjectRoot ".eeg-live\android-platform-tools"
    $platformToolsDir = Join-Path $platformToolsRoot "platform-tools"
    $adbPath = Join-Path $platformToolsDir "adb.exe"

    if (Test-Path $adbPath) {
        Add-ToPathForProcess $platformToolsDir
        Write-Host "ADB:          $adbPath"
        return
    }

    Write-Host "ADB not found. Downloading Android SDK Platform Tools..." -ForegroundColor Yellow

    $downloadUrl = "https://dl.google.com/android/repository/platform-tools-latest-windows.zip"
    $zipPath = Join-Path $platformToolsRoot "platform-tools-latest-windows.zip"
    $extractRoot = Join-Path $platformToolsRoot "extract"

    try {
        New-Item -ItemType Directory -Force -Path $platformToolsRoot | Out-Null

        if (Test-Path $extractRoot) {
            Remove-Item -LiteralPath $extractRoot -Recurse -Force
        }

        Invoke-WebRequest -Uri $downloadUrl -OutFile $zipPath -UseBasicParsing
        Expand-Archive -LiteralPath $zipPath -DestinationPath $extractRoot -Force

        $extractedPlatformTools = Join-Path $extractRoot "platform-tools"
        if (-not (Test-Path (Join-Path $extractedPlatformTools "adb.exe"))) {
            throw "Downloaded Platform Tools archive did not contain adb.exe."
        }

        if (Test-Path $platformToolsDir) {
            Remove-Item -LiteralPath $platformToolsDir -Recurse -Force
        }
        Move-Item -LiteralPath $extractedPlatformTools -Destination $platformToolsDir
        Remove-Item -LiteralPath $extractRoot -Recurse -Force
        Remove-Item -LiteralPath $zipPath -Force

        Add-ToPathForProcess $platformToolsDir
        Write-Host "ADB installed: $adbPath" -ForegroundColor Green
    }
    catch {
        Write-Host "ADB auto-install failed: $($_.Exception.Message)" -ForegroundColor Yellow
        Write-Host "Quest controls will still report ADB unavailable until Android SDK Platform Tools are installed."
    }
}

function Resolve-Python {
    $venvPython = Join-Path $ProjectRoot ".venv\Scripts\python.exe"
    if (Test-Path $venvPython) {
        return $venvPython
    }

    $candidates = @()
    if ($env:PYTHON) {
        $candidates += $env:PYTHON
    }
    foreach ($commandName in @("py", "python")) {
        $command = Get-Command $commandName -ErrorAction SilentlyContinue
        if ($command) {
            $candidates += $command.Source
        }
    }

    foreach ($candidate in $candidates) {
        & $candidate -c "import sys" *> $null
        if ($LASTEXITCODE -eq 0) {
            return $candidate
        }
    }

    Write-Host "Python is not installed or not runnable from PATH. Install Python 3 and rerun .\start.ps1." -ForegroundColor Red
    exit 1
}

function Ensure-ProjectVenv {
    param([string]$BootstrapPython)

    $venvPython = Join-Path $ProjectRoot ".venv\Scripts\python.exe"
    if (Test-Path $venvPython) {
        return $venvPython
    }
    if ($env:PYTHON) {
        return $BootstrapPython
    }

    Write-Host "Creating Python virtual environment: .venv" -ForegroundColor Yellow
    & $BootstrapPython -m venv (Join-Path $ProjectRoot ".venv")
    if ($LASTEXITCODE -ne 0 -or -not (Test-Path $venvPython)) {
        Write-Host "Could not create .venv with $BootstrapPython. Install Python 3 and rerun .\start.ps1." -ForegroundColor Red
        exit 1
    }
    return $venvPython
}

function Ensure-PythonDependencies {
    param([string]$Python)

    if ($SkipDependencyInstall -or $env:EEG_SKIP_PY_DEPS_INSTALL -in @("1", "true", "TRUE", "yes", "YES")) {
        Write-Host "Skipping Python dependency auto-install because it was disabled."
        return
    }

    $requirementsPath = Join-Path $ProjectRoot "requirements.txt"
    if (-not (Test-Path $requirementsPath)) {
        Write-Host "requirements.txt was not found at $requirementsPath" -ForegroundColor Red
        exit 1
    }

    Write-Host "Python dependencies: installing/checking requirements.txt..."
    & $Python -m pip --version *> $null
    if ($LASTEXITCODE -ne 0) {
        & $Python -m ensurepip --upgrade
        if ($LASTEXITCODE -ne 0) {
            Write-Host "pip is not available for $Python." -ForegroundColor Red
            exit 1
        }
    }

    & $Python -m pip install -r $requirementsPath
    if ($LASTEXITCODE -ne 0) {
        Write-Host "Python dependency installation failed. Check network access and requirements.txt." -ForegroundColor Red
        exit 1
    }
}

function Ensure-FrontendDependencies {
    # SmoothieChart 1.36.1 is committed under static/vendor/ (no npm install needed at run time).
    $smoothiePath = Join-Path $ProjectRoot "static\vendor\smoothie-1.36.1.js"
    if (-not (Test-Path -LiteralPath $smoothiePath)) {
        Write-Host "Committed SmoothieChart file static/vendor/smoothie-1.36.1.js is missing. Restore it from git." -ForegroundColor Red
        exit 1
    }
    Write-Host "Frontend chart runtime: local SmoothieChart 1.36.1" -ForegroundColor Green
}

$python = Ensure-ProjectVenv -BootstrapPython (Resolve-Python)
Ensure-PythonDependencies -Python $python
Ensure-FrontendDependencies

& $python -m uvicorn --version *> $null
if ($LASTEXITCODE -ne 0) {
    Write-Host "uvicorn is not installed for $python even after dependency setup." -ForegroundColor Red
    exit 1
}

Ensure-Adb

if ($OpenFirewall) {
    Enable-PrivateNetworkFirewallRule -ListenPort $Port
}

$reloadEnv = if ($env:EEG_RELOAD) { $env:EEG_RELOAD.Trim().ToLowerInvariant() } else { "" }
# Live mode by default: file watching only when explicitly opted in (EEG_RELOAD=1/true/yes/on).
# -NoReload is kept for compatibility and always wins.
$reloadEnabled = -not $NoReload -and $reloadEnv -in @("1", "true", "yes", "on")

$uvicornArgs = @("-m", "uvicorn", "main:app", "--host", $HostAddress, "--port", "$Port", "--workers", "1")
if ($reloadEnabled) {
    $uvicornArgs += "--reload"
    $reloadExcludePatterns = @(
        "data",
        ".eeg-live",
        "tmp",
        ".tmp_pytest",
        ".pytest_cache",
        ".matplotlib-cache",
        ".venv",
        "__pycache__",
        "logs",
        "*.log"
    )
    foreach ($pattern in $reloadExcludePatterns) {
        $uvicornArgs += @("--reload-exclude", $pattern)
    }
}

Write-Host "Starting EEG-VR EMI Server..." -ForegroundColor Green
if ($reloadEnabled) {
    Write-Host "File watching: ON (dev mode, EEG_RELOAD=1, never use during a Run)" -ForegroundColor Yellow
}
else {
    Write-Host "File watching: OFF (live mode)"
}
Write-Host "Project root: $ProjectRoot"
Write-Host "Local access: http://localhost:$Port"
$lanHost = $null
if ($HostAddress -eq "0.0.0.0" -or $HostAddress -eq "::") {
    $lanHost = Get-DefaultIPv4Address
    if ($lanHost -ne "127.0.0.1") {
        Write-Host "LAN access:   http://$($lanHost):$Port" -ForegroundColor Cyan
        Write-Host "Remote use:   open that LAN URL on a trusted machine; Run, Diagnostic, and both Flightdecks use it."
        if (-not $OpenFirewall) {
            Write-Host "Firewall:     if the URL is blocked, rerun an elevated PowerShell with -OpenFirewall (Private networks only)." -ForegroundColor Yellow
        }
    }
    else {
        Write-Host "LAN access:   no non-loopback IPv4 address was detected." -ForegroundColor Yellow
    }
}
else {
    Write-Host "Bound address: $HostAddress"
    if ($HostAddress -eq "127.0.0.1" -or $HostAddress -eq "localhost" -or $HostAddress -eq "::1") {
        Write-Host "LAN access:   disabled by the selected HostAddress." -ForegroundColor Yellow
    }
    else {
        Write-Host "LAN access:   http://$($HostAddress):$Port" -ForegroundColor Cyan
    }
}
if ($VrLaunchBaseUrl) {
    Write-Host "VR Wi-Fi URL: $env:VR_LAUNCH_BASE_URL (explicit override)"
}
else {
    Write-Host "VR Wi-Fi URL: follows the operator page origin dynamically"
}
Write-Host "VR USB URL:   http://127.0.0.1:$Port (ADB reverse; experiment runs)"
Write-Host "Security:     use only on a trusted LAN; this operator UI controls attached experiment hardware."
Write-Host "Runtime log:  logs\app.log"
Write-Host "Debug log:    logs\diagnostics.log"
Write-Host "Error log:    logs\errors.log"

if ($MainTestMode) {
    if ($reloadEnabled) {
        Write-Host "Main test mode never runs with file watching (EEG_RELOAD); unset it." -ForegroundColor Red
        exit 1
    }
    $python = (Resolve-Path -LiteralPath $python).Path
    $mainTestRoot = (& $python -m eeg.main_test_mode where).Trim()
    if (-not (Test-Path -LiteralPath (Join-Path $mainTestRoot ".main_test_root.json"))) {
        if (Test-Path -LiteralPath $mainTestRoot) {
            Write-Host "$mainTestRoot exists but is not a Main test root; refusing." -ForegroundColor Red
            exit 1
        }
        Write-Host "Seeding the Main test root: COPYING the Main admission records (no recordings) into $mainTestRoot ..."
        & $python -m eeg.main_test_mode seed
        if ($LASTEXITCODE -ne 0) { exit 1 }
    }
    $env:EEGVR_LOG_ARCHIVE_DIR = Join-Path $mainTestRoot "archive\logs"
    Remove-Item Env:EEG_EMULATED_SD_DIR -ErrorAction SilentlyContinue
    Remove-Item Env:EEG_CMS_DIR -ErrorAction SilentlyContinue
    Set-Location $mainTestRoot
    $uvicornArgs += @("--app-dir", $ProjectRoot)
    Write-Host "MAIN TEST MODE: technical validation, not study data" -ForegroundColor Red
    Write-Host "Test root:    $mainTestRoot"
}

& $python @uvicornArgs
