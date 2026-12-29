# tools/bootstrap.ps1
# Unified bootstrap for Windows PowerShell 5.1+

param(
    [string]$JoinCode = "",
    [string]$Role = "",
    [switch]$Dev,
    [ValidateSet("", "python", "go")]
    [string]$SidecarImplementation = "",
    [string]$AdaosdBinary = "",
    [switch]$BuildVendoredYPy,
    [switch]$WithoutUv,
    [switch]$RuntimeOnly,
    [switch]$NoVoice,
    [switch]$NoPairingOutput,
    [ValidateSet("auto", "always", "never")]
    [string]$InstallService = "auto",
    [string]$ServeHost = "127.0.0.1",
    [int]$ServePort = 8777,
    [int]$ControlPort = 8777,
    [string]$RootUrl = "https://api.inimatic.com",
    [string]$Rev = "main",
    [string]$ZoneId = "",
    [ValidateSet("en", "ru")]
    [string]$Language = $(if ($env:ADAOS_LANG) { $env:ADAOS_LANG } else { "en" }),
    [ValidateSet("default", "base")]
    [string]$Preset = "default",
    [string]$WorkspaceRegistryRepo = $env:ADAOS_WORKSPACE_REGISTRY_REPO
)

$ErrorActionPreference = "Stop"
$clientSubPath = "src\adaos\integrations\adaos-client"
$backendSubPath = "src\adaos\integrations\adaos-backend"
$infraSubPath = "src\adaos\integrations\infra-inimatic"
$rasaSubPath = "src\adaos\integrations\rasa-port"

# Ensure we operate from repo root even if invoked from elsewhere.
$repoRoot = Resolve-Path (Join-Path $PSScriptRoot "..")
Set-Location $repoRoot
$managedRuntimeReady = $env:ADAOS_BOOTSTRAP_RUNTIME_READY -eq '1'
if (-not $Dev -and -not $BuildVendoredYPy -and -not $managedRuntimeReady -and $env:ADAOS_BOOTSTRAP_MODE -ne 'venv' -and -not (Test-Path -LiteralPath (Join-Path $repoRoot '.git'))) {
    $region = if ($ZoneId) { $ZoneId } elseif ($env:ADAOS_ZONE_ID) { $env:ADAOS_ZONE_ID } else { 'global' }
    $distributionRoot = if ($PSBoundParameters.ContainsKey('RootUrl')) { $RootUrl } elseif ($region -eq 'ru') { 'https://ru.api.inimatic.com' } else { 'https://api.inimatic.com' }
    $configure = @()
    foreach ($key in $PSBoundParameters.Keys) {
        if ($key -in @('WithoutUv','RuntimeOnly','RootUrl')) { continue }
        $value = $PSBoundParameters[$key]
        if ($value -is [System.Management.Automation.SwitchParameter]) { if ($value.IsPresent) { $configure += '-' + $key } }
        else { $configure += @('-' + $key,[string]$value) }
    }
    $configure += @('-RootUrl',$distributionRoot)
    & (Join-Path $PSScriptRoot 'bootstrap-distribution.ps1') -Dest $repoRoot.Path -SourceDir $repoRoot.Path -DistributionRoot $distributionRoot -ZoneId $region -Rev $Rev -WithoutUv:$WithoutUv -RuntimeOnly:$RuntimeOnly -ConfigureArgs $configure
    exit $LASTEXITCODE
}
if (-not [string]::IsNullOrWhiteSpace($ZoneId)) {
    $ZoneId = $ZoneId.Trim().ToLower()
    if ($ZoneId -notmatch '^[a-z]{2}$') {
        throw "ZoneId must be a two-letter lowercase country/region code (example: ru)"
    }
}
function Get-PythonCandidates {
    $minPy = [version]"3.11.9"
    $maxPyExclusive = [version]"3.12.0"
    $cands = @()

    if (Get-Command py -ErrorAction SilentlyContinue) {
        $lines = & py -0p 2>$null
        foreach ($ln in $lines) {
            if ($ln -match "(?<path>[A-Za-z]:\\.+?python\.exe)\s*$") {
                $path = $Matches["path"]
                try {
                    $out = & "$path" -c "import sys,platform; print(f'{sys.version_info[0]}.{sys.version_info[1]}.{sys.version_info[2]}|{platform.architecture()[0]}')" 2>$null
                    $ver,$arch = $out.Split("|")
                    $v = [version]$ver
                    if ($v -lt $minPy -or $v -ge $maxPyExclusive) { continue }
                    $cands += [pscustomobject]@{
                        Version = $v
                        Arch    = ($arch -replace '-bit','')
                        Path    = $path
                    }
                }
                catch { }
            }
        }
    }

    if (-not $cands -and (Get-Command python -ErrorAction SilentlyContinue)) {
        try {
            $out = & python -c "import sys,platform; print(f'{sys.version_info[0]}.{sys.version_info[1]}.{sys.version_info[2]}|{platform.architecture()[0]}')" 2>$null
            $ver,$arch = $out.Split("|")
            $v = [version]$ver
            if ($v -ge $minPy -and $v -lt $maxPyExclusive) {
                $cands += [pscustomobject]@{
                    Version = $v
                    Arch    = ($arch -replace '-bit','')
                    Path    = (Get-Command python).Source
                }
            }
        }
        catch { }
    }

    $cands | Sort-Object Version -Descending -Unique
}

function Resolve-EffectiveRootUrl {
    param(
        [string]$RootUrlValue,
        [string]$ZoneValue
    )
    $normalizedZone = [string]$ZoneValue
    if ([string]::IsNullOrWhiteSpace($normalizedZone)) { $normalizedZone = "" }
    $normalizedZone = $normalizedZone.Trim().ToLower()
    if ($normalizedZone -notmatch '^[a-z]{2}$') { $normalizedZone = "" }
    $normalizedRoot = [string]$RootUrlValue
    if ([string]::IsNullOrWhiteSpace($normalizedRoot)) { $normalizedRoot = "https://api.inimatic.com" }
    $normalizedRoot = $normalizedRoot.Trim().TrimEnd("/")
    if ($normalizedZone -eq "ru" -and $normalizedRoot -in @("https://api.inimatic.com", "http://api.inimatic.com")) {
        return "https://$normalizedZone.api.inimatic.com"
    }
    return $normalizedRoot
}

function Write-EnvVar {
    param(
        [Parameter(Mandatory = $true)][string]$Key,
        [Parameter(Mandatory = $true)][string]$Value,
        [string]$EnvFile = ".env"
    )
    if ([string]::IsNullOrWhiteSpace($Key)) { return }
    $escapedKey = [regex]::Escape($Key)
    if (-not (Test-Path $EnvFile)) {
        New-Item -ItemType File -Path $EnvFile -Force | Out-Null
    }
    $lines = @()
    if (Test-Path $EnvFile) {
        $lines = @(Get-Content $EnvFile -ErrorAction SilentlyContinue)
    }
    $updated = $false
    for ($i = 0; $i -lt $lines.Count; $i++) {
        if ($lines[$i] -match "^${escapedKey}=") {
            $lines[$i] = "$Key=$Value"
            $updated = $true
            break
        }
    }
    if (-not $updated) {
        $lines += "$Key=$Value"
    }
    Set-Content -Path $EnvFile -Value $lines
}

function Ensure-RequiredSubmodules {
    if (-not (Get-Command git -ErrorAction SilentlyContinue)) {
        Write-Warning "git not found; required submodule $rasaSubPath cannot be initialized automatically."
        return
    }
    if (-not (Test-Path ".git")) {
        if (-not (Test-Path (Join-Path $rasaSubPath "pyproject.toml"))) {
            Write-Warning "Repository is not a git checkout; required submodule $rasaSubPath is unavailable in archive mode."
        }
        return
    }
    if (Test-Path (Join-Path $rasaSubPath "pyproject.toml")) { return }

    Write-Host "Initializing required submodule: $rasaSubPath"
    & git submodule sync -- $rasaSubPath
    if ($LASTEXITCODE -ne 0) { Write-Warning "git submodule sync failed for $rasaSubPath"; return }
    & git submodule update --init --recursive $rasaSubPath
    if ($LASTEXITCODE -ne 0) { Write-Warning "git submodule update failed for $rasaSubPath"; return }
    if ((Test-Path (Join-Path $rasaSubPath ".git")) -and -not (Test-Path (Join-Path $rasaSubPath "pyproject.toml"))) {
        Write-Warning "$rasaSubPath worktree is incomplete; restoring from HEAD..."
        & git -C $rasaSubPath restore --source=HEAD --worktree .
        & git -C $rasaSubPath restore --source=HEAD --staged .
    }
}

function Show-BootstrapConfig {
    Write-Host ""
    Write-Host "Bootstrap config:"
    Write-Host ("  repo_root:      {0}" -f $PWD.Path)
    Write-Host ("  env_file:       {0}" -f (Join-Path $PWD ".env"))
    Write-Host ("  env_type:       {0}" -f $env:ENV_TYPE)
    Write-Host ("  adaos_base_dir: {0}" -f $env:ADAOS_BASE_DIR)
    Write-Host ("  dev_mode:       {0}" -f $(if ($Dev) { "1" } else { "0" }))
    Write-Host ("  workspace_registry_repo: {0}" -f $WorkspaceRegistryRepo)
    Write-Host ""
}

function Wait-ForAutostartActivation {
    param(
        [int]$TimeoutSec = 45
    )
    $deadline = (Get-Date).AddSeconds($TimeoutSec)
    while ((Get-Date) -lt $deadline) {
        try {
            $result = Invoke-AdaosForBootstrap autostart status --json
            if ($result.ExitCode -eq 0 -and -not [string]::IsNullOrWhiteSpace($result.Output)) {
                $asObj = $result.Output | ConvertFrom-Json
                $active = $asObj.active
                $listening = $asObj.listening
                if (($active -eq $true) -and ($listening -ne $false)) {
                    if ($env:ENV_TYPE -ne "dev" -or
                        ($asObj.enabled -eq $true -and $listening -eq $true -and $asObj.supervisor_source_mode -eq "checkout" -and $asObj.server_owner.source -eq "supervisor")) {
                        return $true
                    }
                }
            }
        }
        catch { }
        Start-Sleep -Seconds 2
    }
    return $false
}

function Show-AutostartDiagnostics {
    Write-Host ""
    Write-Host "Autostart diagnostics:"
    $asObj = $null
    try {
        $result = Invoke-AdaosForBootstrap autostart status --json
        if ($result.ExitCode -eq 0 -and -not [string]::IsNullOrWhiteSpace($result.Output)) {
            Write-Host $result.Output.Trim()
            $asObj = $result.Output | ConvertFrom-Json
        }
        else {
            Write-Host "  autostart status json: unavailable"
        }
    }
    catch {
        Write-Host "  autostart status json: unavailable"
    }

    if (Get-Command systemctl -ErrorAction SilentlyContinue) {
        $systemctlArgs = @()
        if ($asObj -and $asObj.scope -eq "user") {
            $systemctlArgs = @("--user")
        }
        Write-Host ""
        Write-Host ("systemctl {0} status adaos.service:" -f ($systemctlArgs -join " "))
        try { & systemctl @systemctlArgs --no-pager -l status adaos.service 2>&1 | Out-Host } catch { }
        if (Get-Command journalctl -ErrorAction SilentlyContinue) {
            Write-Host ""
            Write-Host ("journalctl {0} -u adaos.service (last 40 lines):" -f ($systemctlArgs -join " "))
            try { & journalctl @systemctlArgs -u adaos.service -n 40 --no-pager 2>&1 | Out-Host } catch { }
        }
    }
    elseif (Get-Command schtasks -ErrorAction SilentlyContinue) {
        Write-Host ""
        Write-Host "schtasks /Query /TN AdaOS /V /FO LIST:"
        try { schtasks /Query /TN "AdaOS" /V /FO LIST 2>&1 | Out-Host } catch { }
    }
    Write-Host ""
}

& (Join-Path $PSScriptRoot 'init\windows\init.ps1') -Dest $repoRoot.Path -Dev:$Dev -CheckPathsOnly
Ensure-RequiredSubmodules

if (-not $managedRuntimeReady) {
Write-Host "Searching for installed Python..."
$pyCands = Get-PythonCandidates
if (-not $pyCands -or $pyCands.Count -eq 0) {
    $bootstrapMode = [string]$env:ADAOS_BOOTSTRAP_MODE
    if ([string]::IsNullOrWhiteSpace($bootstrapMode)) { $bootstrapMode = "" }
    if ($bootstrapMode.ToLower() -ne "venv") {
        Write-Warning "No system Python found. Falling back to uv-based bootstrap (no system Python required)."
        & (Join-Path $PSScriptRoot "bootstrap_uv.ps1") `
            -JoinCode $JoinCode `
            -Role $Role `
            -Dev:$Dev `
            -SidecarImplementation $SidecarImplementation `
            -AdaosdBinary $AdaosdBinary `
            -BuildVendoredYPy:$BuildVendoredYPy `
            -NoVoice:$NoVoice `
            -NoPairingOutput:$NoPairingOutput `
            -InstallService $InstallService `
            -ServeHost $ServeHost `
            -ServePort $ServePort `
            -ControlPort $ControlPort `
            -RootUrl $RootUrl `
            -Rev $Rev `
            -ZoneId $ZoneId `
            -Language $Language `
            -Preset $Preset
        exit $LASTEXITCODE
    }
    Write-Host "No supported Python found. Install Python >=3.11.9,<3.12 and re-run (or run tools\\bootstrap_uv.ps1)." -ForegroundColor Red
    exit 1
}

$default = $pyCands | Where-Object { $_.Arch -eq "x64" } | Select-Object -First 1
if (-not $default) { $default = $pyCands | Select-Object -First 1 }

Write-Host ""
Write-Host "Available supported Python (>=3.11.9,<3.12):"
for ($i=0; $i -lt $pyCands.Count; $i++) {
    $mark = ""
    if ($pyCands[$i].Path -eq $default.Path) { $mark = " (default)" }
    Write-Host ("  [{0}] {1} {2} -> {3}{4}" -f $i, $pyCands[$i].Version, $pyCands[$i].Arch, $pyCands[$i].Path, $mark)
}

$chosen = $default
Write-Host ("Using Python {0} {1} -> {2}" -f $chosen.Version, $chosen.Arch, $chosen.Path) -ForegroundColor Green


function Get-VenvPyVersion {
    if (Test-Path ".venv\Scripts\python.exe") {
        & .\.venv\Scripts\python.exe -c "import sys;print(f'{sys.version_info[0]}.{sys.version_info[1]}.{sys.version_info[2]}')" 2>$null
    }
    else {
        return $null
    }
}

$venvVer = Get-VenvPyVersion
if ($venvVer) {
    if ([version]$venvVer -ne $chosen.Version) {
        Write-Host "Existing .venv is $venvVer; recreating for $($chosen.Version)..."
        try { Remove-Item -Recurse -Force .venv } catch { }
    }
}

if (!(Test-Path ".venv")) {
    Write-Host "Creating .venv..."
    & $chosen.Path -m venv .venv
    if ($LASTEXITCODE -ne 0) { Write-Host "Failed to create venv." -ForegroundColor Red; exit 1 }
}

Write-Host "Installing Python deps (editable)..."

# Best-effort: avoid Windows file-lock issues when pip tries to update console-script wrappers (adaos.exe).
try {
    $running = @()
    $running += @(Get-Process adaos -ErrorAction SilentlyContinue)
    $running += @(Get-CimInstance Win32_Process -ErrorAction SilentlyContinue | Where-Object {
        (($_.Name -match '^python(?:w)?\.exe$') -or ($_.Name -match '^py(?:thon)?(?:w)?\.exe$')) -and
        ($_.CommandLine -match '(?:^|[ "\''])-m[ "\'']+adaos(?:[ "\'']|$)')
    })
    if ($running.Count -gt 0) {
        Write-Warning "Found running AdaOS process(es). Close/stop them before reinstalling dependencies to avoid WinError 32 (locked adaos.exe). Prefer running API via .\\.venv\\Scripts\\python.exe -m adaos ..."
    }
}
catch { }

# Best-effort cleanup for interrupted installs (pip can leave '~adaos-*.dist-info' behind).
try {
    $sp = Join-Path $PWD ".venv\\Lib\\site-packages"
    if (Test-Path $sp) {
        Get-ChildItem -Path $sp -Directory -Filter "~adaos-*.dist-info" -ErrorAction SilentlyContinue | ForEach-Object {
            try { Remove-Item -Recurse -Force $_.FullName -ErrorAction SilentlyContinue } catch { }
        }
    }
}
catch { }

.\.venv\Scripts\python.exe -m pip install -U pip
if ($LASTEXITCODE -ne 0) { Write-Host "pip upgrade failed." -ForegroundColor Red; exit 1 }
$userInstallSpec = if ($Dev) { ".[dev]" } else { "." }
if ($BuildVendoredYPy) {
    if (-not (Get-Command cargo -ErrorAction SilentlyContinue)) {
        Write-Host "Rust/Cargo >=1.72 is required with -BuildVendoredYPy. Install Rust with rustup." -ForegroundColor Red
        exit 1
    }
    if ([string]::IsNullOrWhiteSpace($env:CARGO_TARGET_DIR)) {
        $env:CARGO_TARGET_DIR = Join-Path $PWD "vendor\y-py\target"
    }
    .\.venv\Scripts\python.exe -m pip install -e .[dev]
    if ($LASTEXITCODE -ne 0) { Write-Host "pip install -e . failed." -ForegroundColor Red; exit 1 }
    .\.venv\Scripts\python.exe -m pip install --force-reinstall --no-deps .\vendor\y-py
    if ($LASTEXITCODE -ne 0) { Write-Host "vendored y-py install failed." -ForegroundColor Red; exit 1 }
}
else {
    $yPyWheelhouse = Join-Path $PWD ".adaos\bootstrap\wheels"
    .\.venv\Scripts\python.exe tools\install_patched_y_py.py --installer pip --wheelhouse $yPyWheelhouse
    if ($LASTEXITCODE -ne 0) { Write-Host "published patched y-py wheel installation failed." -ForegroundColor Red; exit 1 }
    .\.venv\Scripts\python.exe -m pip install --find-links $yPyWheelhouse --only-binary :all: -e $userInstallSpec
    if ($LASTEXITCODE -ne 0) { Write-Host "pip install -e . failed." -ForegroundColor Red; exit 1 }
}
.\.venv\Scripts\python.exe tools\install_patched_y_py.py --check
if ($LASTEXITCODE -ne 0) { Write-Host "AdaOS patched y-py verification failed." -ForegroundColor Red; exit 1 }

try {
    .\.venv\Scripts\python.exe -c "import adaos; print('adaos import ok')" | Out-Null
}
catch {
    Write-Host "AdaOS is not importable from .venv. Try:" -ForegroundColor Yellow
    Write-Host "  .\\.venv\\Scripts\\python.exe -m pip install -e $userInstallSpec" -ForegroundColor Yellow
    exit 1
}

} else {
    $managedPython = Join-Path $repoRoot '.venv/Scripts/python.exe'
    if (-not (Test-Path -LiteralPath $managedPython)) { throw 'Managed environment has not been prepared' }
    & $managedPython -c "import sys;from pathlib import Path;assert (3,11,9)<=sys.version_info[:3]<(3,12,0);assert Path(sys.base_prefix).resolve().is_relative_to(Path('.adaos/runtime').resolve())"
    if ($LASTEXITCODE -ne 0) { throw 'Managed environment identity verification failed' }
    Write-Host 'Using the verified managed runtime and its already installed dependencies.'
    if ($RuntimeOnly) { exit 0 }
}

# .env bootstrap
if (!(Test-Path ".env")) {
    $envTemplate = if ($Dev -or $env:ENV_TYPE -eq "dev") { ".env.example" } else { ".env.prod.sample" }
    if (Test-Path -LiteralPath $envTemplate) {
        Copy-Item -LiteralPath $envTemplate -Destination ".env"
        Write-Host ".env created from $envTemplate"
    }
}
if (-not [string]::IsNullOrWhiteSpace($ZoneId)) {
    Write-EnvVar -Key "ADAOS_ZONE_ID" -Value $ZoneId.Trim().ToLower() -EnvFile ".env"
}
if ($Dev) {
    Write-EnvVar -Key "ENV_TYPE" -Value "dev" -EnvFile ".env"
}
if (-not [string]::IsNullOrWhiteSpace($WorkspaceRegistryRepo)) {
    Write-EnvVar -Key "ADAOS_WORKSPACE_REGISTRY_REPO" -Value $WorkspaceRegistryRepo -EnvFile ".env"
    $env:ADAOS_WORKSPACE_REGISTRY_REPO = $WorkspaceRegistryRepo
}

# Default webspace content (scenarios + skills)
# Keep logic inside `adaos install` so presets stay consistent across platforms.
$envType = $env:ENV_TYPE
if ([string]::IsNullOrWhiteSpace($envType) -and (Test-Path ".env")) {
    try {
        $m = Select-String -Path ".env" -Pattern "^\s*ENV_TYPE\s*=" -SimpleMatch:$false | Select-Object -First 1
        if ($m -and $m.Line) {
            $v = ($m.Line -split "=", 2)[1].Trim().Trim("'").Trim('"')
            if (-not [string]::IsNullOrWhiteSpace($v)) { $envType = $v }
        }
    }
    catch { }
}
if ($Dev) { $envType = "dev" }
if ([string]::IsNullOrWhiteSpace($envType)) { $envType = "prod" }
$env:ENV_TYPE = $envType
$autostartSourceArg = "--managed-slot"
if ($envType -eq "dev") {
    Write-EnvVar -Key "ADAOS_SUPERVISOR_ENABLED" -Value "1" -EnvFile ".env"
    Write-EnvVar -Key "ADAOS_SUPERVISOR_IMPLEMENTATION" -Value "python" -EnvFile ".env"
    $env:ADAOS_SUPERVISOR_ENABLED = "1"
    $env:ADAOS_SUPERVISOR_IMPLEMENTATION = "python"
    $autostartSourceArg = "--checkout"
    if ($InstallService -eq "auto") { $InstallService = "always" }
}

if ([string]::IsNullOrWhiteSpace($env:ADAOS_BASE_DIR)) {
    if ($envType -eq "dev") {
        $env:ADAOS_BASE_DIR = (Join-Path $PWD ".adaos")
    }
    else {
        $env:ADAOS_BASE_DIR = (Join-Path $HOME ".adaos")
    }
}
$profileArgs = @("--base-dir", $env:ADAOS_BASE_DIR, "--dotenv", (Join-Path $PWD ".env"))
if ($SidecarImplementation) { $profileArgs += @("--implementation", $SidecarImplementation.ToLowerInvariant()) }
& .\.venv\Scripts\python.exe -B -m adaos.services.realtime_profile @profileArgs
if ($LASTEXITCODE -ne 0) { throw "Realtime profile rejected; existing Yjs authority was not changed" }
if ($AdaosdBinary -and $SidecarImplementation -ne "go") { throw "-AdaosdBinary requires -SidecarImplementation go" }
if ($SidecarImplementation) {
    $SidecarImplementation = $SidecarImplementation.ToLowerInvariant()
    if ($SidecarImplementation -eq "go") {
        $binary = if ($AdaosdBinary) { $AdaosdBinary } else { $env:ADAOS_REALTIME_GO_BINARY }
        if ($binary) {
            $binary = (Resolve-Path -LiteralPath $binary).Path
            if (-not (Test-Path -LiteralPath $binary -PathType Leaf)) { throw "AdaosdBinary must be a regular file" }
            Write-EnvVar -Key "ADAOS_REALTIME_GO_BINARY" -Value $binary -EnvFile ".env"
            $env:ADAOS_REALTIME_GO_BINARY = $binary
        }
    }
    Write-EnvVar -Key "ADAOS_SIDECAR_IMPLEMENTATION" -Value $SidecarImplementation -EnvFile ".env"
    Write-EnvVar -Key "ADAOS_REALTIME_IMPLEMENTATION" -Value $SidecarImplementation -EnvFile ".env"
    $env:ADAOS_SIDECAR_IMPLEMENTATION = $SidecarImplementation
    $env:ADAOS_REALTIME_IMPLEMENTATION = $SidecarImplementation
}
New-Item -ItemType Directory -Force -Path $env:ADAOS_BASE_DIR | Out-Null
Show-BootstrapConfig

function Invoke-Adaos {
    param(
        [Parameter(ValueFromRemainingArguments = $true)]
        [string[]]$Args
    )
    & .\.venv\Scripts\python.exe -m adaos @Args
}

function Invoke-AdaosForBootstrap {
    param(
        [Parameter(ValueFromRemainingArguments = $true)]
        [string[]]$Args
    )
    # Windows PowerShell 5.1 promotes native stderr records to PowerShell errors.
    # AdaOS writes diagnostic logs to stderr even when a command succeeds.
    $previousErrorActionPreference = $ErrorActionPreference
    try {
        $ErrorActionPreference = "Continue"
        $output = Invoke-Adaos @Args 2>$null | Out-String
        $exitCode = $LASTEXITCODE
    }
    finally {
        $ErrorActionPreference = $previousErrorActionPreference
    }
    return [PSCustomObject]@{
        ExitCode = $exitCode
        Output = $output
    }
}

Write-Host "Detecting git availability (adaos git autodetect)..."
try { Invoke-Adaos git autodetect | Out-Null } catch { }

$effectiveRootUrl = Resolve-EffectiveRootUrl -RootUrlValue $RootUrl -ZoneValue $ZoneId
$env:ADAOS_REV = $Rev
$env:ADAOS_API_BASE = $effectiveRootUrl
if (-not [string]::IsNullOrWhiteSpace($ZoneId)) {
    $env:ADAOS_ZONE_ID = $ZoneId.Trim().ToLower()
}
$Language = $Language.Trim().ToLower()
$env:ADAOS_LANG = $Language
Write-EnvVar -Key "ADAOS_LANG" -Value $Language -EnvFile ".env"
$desiredRole = if (-not [string]::IsNullOrWhiteSpace($Role)) {
    $Role.Trim().ToLower()
} elseif (-not [string]::IsNullOrWhiteSpace($JoinCode)) {
    "member"
} else {
    "hub"
}
if ($desiredRole -notin @("hub", "member")) {
    throw "Invalid Role '$desiredRole' (expected hub|member)."
}
if (-not [string]::IsNullOrWhiteSpace($JoinCode)) {
    Write-Host "Joining subnet via join-code..."
    Invoke-Adaos node join --code $JoinCode --root $effectiveRootUrl
    if ($LASTEXITCODE -ne 0) { throw "adaos node join failed (see output above)." }
}
Write-Host "Setting node role: $desiredRole"
Invoke-Adaos node role set --role $desiredRole
if ($LASTEXITCODE -ne 0) { throw "adaos node role set failed (check output above)." }
if ($desiredRole -eq "hub") {
    Write-Host "Initializing Root subnet (adaos dev root init)..."
    Invoke-Adaos dev root init | Out-Null
    if ($LASTEXITCODE -ne 0) { throw "adaos dev root init failed (check output above)." }
}

function Configure-RasaNlu {
    if ($NoVoice -or $Preset -eq "base") {
        $env:ADAOS_NLU_RASA = "0"
        Write-EnvVar -Key "ADAOS_NLU_RASA" -Value "0" -EnvFile ".env"
        $reason = if ($NoVoice) { "-NoVoice" } else { "the base preset" }
        Write-Host "Optional Rasa NLU service disabled by $reason."
        return
    }
    Write-Host "Rasa NLU will be prepared as an optional AdaOS service-skill."
}

Write-Host "Installing default webspace content (adaos install)..."
$installArgs = @("install", "--preset", $Preset, "--language", $Language)
if ($NoVoice -or $Preset -eq "base") {
    $installArgs += "--no-rasa-nlu"
    $installArgs += "--no-train-nlu"
}
Configure-RasaNlu
Invoke-Adaos @installArgs
if ($LASTEXITCODE -ne 0) {
    throw "Required default Applications installation failed (check output above)."
}

function Test-TcpPortAvailable {
    param(
        [Parameter(Mandatory = $true)][int]$Port
    )
    try {
        # Bind to Any to detect collisions across all local interfaces.
        $listener = [System.Net.Sockets.TcpListener]::new([System.Net.IPAddress]::Any, $Port)
        $listener.Start()
        $listener.Stop()
        return $true
    }
    catch {
        return $false
    }
}

function Ensure-ServePortForJoin {
    if ([string]::IsNullOrWhiteSpace($JoinCode)) { return }

    $servePortExplicit = $PSBoundParameters.ContainsKey("ServePort")
    $controlPortExplicit = $PSBoundParameters.ContainsKey("ControlPort")

    if (-not $servePortExplicit) {
        $cands = @(8778, 8779, 8780, 8781, 8782)
        foreach ($p in $cands) {
            if (Test-TcpPortAvailable -Port $p) { $ServePort = $p; break }
        }
    }
    if (-not $controlPortExplicit) {
        $ControlPort = $ServePort
    }
}

Ensure-ServePortForJoin

function ConvertTo-PowerShellLiteral {
    param(
        [Parameter(Mandatory = $true)][string]$Value
    )
    return "'" + $Value.Replace("'", "''") + "'"
}

function Start-AdaosApiDetached {
    param(
        [Parameter(Mandatory = $true)][string]$BindHost,
        [Parameter(Mandatory = $true)][int]$BindPort
    )
    $pythonExe = (Resolve-Path ".\.venv\Scripts\python.exe").Path
    $repoDir = (Resolve-Path ".").Path
    Start-Process `
        -FilePath $pythonExe `
        -WorkingDirectory $repoDir `
        -WindowStyle Hidden `
        -ArgumentList @("-u", "-m", "adaos", "api", "serve", "--host", $BindHost, "--port", "$BindPort") `
        | Out-Null
}

function Get-AdaosNodeYamlField {
    param(
        [Parameter(Mandatory = $true)][string]$FieldName
    )
    $nodeYaml = Join-Path $env:ADAOS_BASE_DIR "node.yaml"
    if (!(Test-Path $nodeYaml)) { return $null }
    try {
        $py = ".\\.venv\\Scripts\\python.exe"
        $val = & $py -c "import sys,yaml,pathlib; p=pathlib.Path(sys.argv[1]); d=yaml.safe_load(p.read_text(encoding='utf-8')) or {}; v=d.get(sys.argv[2]); print('' if v is None else v)" $nodeYaml $FieldName 2>$null
        if ([string]::IsNullOrWhiteSpace($val)) { return $null }
        return ($val.Trim())
    }
    catch { return $null }
}

function Get-AdaosRuntimeStateField {
    param(
        [Parameter(Mandatory = $true)][string]$FieldName
    )
    $runtimeJson = Join-Path $env:ADAOS_BASE_DIR "state/node_runtime.json"
    if (!(Test-Path $runtimeJson)) { return $null }
    try {
        $py = ".\\.venv\\Scripts\\python.exe"
        $val = & $py -c "import sys,json,pathlib; p=pathlib.Path(sys.argv[1]); d=json.loads(p.read_text(encoding='utf-8')) if p.exists() else {}; v=d.get(sys.argv[2]) if isinstance(d, dict) else None; print('' if v is None else v)" $runtimeJson $FieldName 2>$null
        if ([string]::IsNullOrWhiteSpace($val)) { return $null }
        return ($val.Trim())
    }
    catch { return $null }
}

function Wait-AdaosReady {
    param(
        [int]$TimeoutSec = 120
    )
    $token = Get-AdaosRuntimeStateField -FieldName "token"
    if (-not $token) { $token = Get-AdaosNodeYamlField -FieldName "token" }
    if (-not $token) { $token = "dev-local-token" }
    $expectedNodeId = Get-AdaosNodeYamlField -FieldName "node_id"
    $base = "http://$ServeHost`:$ControlPort"
    $url = "$base/api/node/status"

    $deadline = (Get-Date).AddSeconds($TimeoutSec)
    while ((Get-Date) -lt $deadline) {
        try {
            $resp = Invoke-RestMethod -Method Get -Uri $url -Headers @{ "X-AdaOS-Token" = $token } -TimeoutSec 2
            if ($resp -and $expectedNodeId -and $resp.node_id -and ($resp.node_id -ne $expectedNodeId)) {
                Start-Sleep -Seconds 1
                continue
            }
            if ($resp -and $resp.ready -eq $true) { return $resp }
        }
        catch { }
        Start-Sleep -Seconds 2
    }
    return $null
}

function Show-QrIfAvailable {
    param([Parameter(Mandatory = $true)][string]$Text)
    if ([string]::IsNullOrWhiteSpace($Text)) { return }
    try {
        $cmd = Get-Command qrencode -ErrorAction SilentlyContinue
        if (-not $cmd) { return }
        Write-Host ""
        Write-Host "     (QR)"
        & qrencode -t ANSIUTF8 $Text 2>$null
        Write-Host ""
    }
    catch { }
}

function Show-OptionalModulesNote {
    $missing = New-Object System.Collections.Generic.List[string]
    if (-not (Test-Path (Join-Path $clientSubPath "package.json"))) { $missing.Add($clientSubPath) }
    if (-not (Test-Path (Join-Path $backendSubPath "package.json"))) { $missing.Add($backendSubPath) }
    if (-not (Test-Path (Join-Path $infraSubPath "README.md"))) { $missing.Add($infraSubPath) }

    Write-Host ""
    Write-Host "Optional private modules:"
    Write-Host ("  Client:  {0}" -f $clientSubPath)
    Write-Host ("  Backend: {0}" -f $backendSubPath)
    Write-Host ("  Infra:   {0}" -f $infraSubPath)
    if ($missing.Count -gt 0) {
        Write-Host "  Missing locally. Initialize only if you need them:"
        Write-Host ("    git submodule update --init --recursive {0}" -f ($missing -join " "))
    }
}

try {
    $roleNow = Get-AdaosNodeYamlField -FieldName "role"
    $hubNow = Get-AdaosRuntimeStateField -FieldName "hub_url"
    $subnetNow = Get-AdaosNodeYamlField -FieldName "subnet_id"
    $nodeNow = Get-AdaosNodeYamlField -FieldName "node_id"
    if ($roleNow -or $hubNow) {
        Write-Host ("Local bootstrap/runtime state: node_id={0} subnet_id={1} role={2} hub_url={3}" -f $nodeNow, $subnetNow, $roleNow, $hubNow)
    }
}
catch { }

Write-Host ("Runtime state targets: {0} + {1}" -f (Join-Path $env:ADAOS_BASE_DIR "node.yaml"), (Join-Path $env:ADAOS_BASE_DIR "state/node_runtime.json"))
Write-Host ("Starting AdaOS API ({0}:{1}) ..." -f $ServeHost, $ServePort)
$serviceInstalled = $false
if ($InstallService -ne "never") {
    try {
        $autostartEnableResult = Invoke-AdaosForBootstrap autostart enable $autostartSourceArg --host $ServeHost --port $ServePort
        $autostartEnableOutput = $autostartEnableResult.Output
        if ($autostartEnableResult.ExitCode -eq 0) {
            $serviceInstalled = $true
            Write-Host "Autostart installed (adaos autostart enable)."
        }
        else {
            Write-Warning "autostart enable failed."
            if (-not [string]::IsNullOrWhiteSpace($autostartEnableOutput)) {
                Write-Host $autostartEnableOutput.Trim()
            }
            Show-AutostartDiagnostics
        }
    }
    catch {
        Write-Warning "autostart enable failed: $($_.Exception.Message)"
        if (-not [string]::IsNullOrWhiteSpace($autostartEnableOutput)) {
            Write-Host $autostartEnableOutput.Trim()
        }
        Show-AutostartDiagnostics
    }
}

if ($serviceInstalled) {
    try { schtasks /Run /TN "AdaOS" | Out-Null } catch { }
    $activationGrace = if ($envType -eq "dev") { 120 } else { 45 }
    if (-not (Wait-ForAutostartActivation -TimeoutSec $activationGrace)) {
        Write-Warning "Autostart did not become active within startup grace period."
        Show-AutostartDiagnostics
        $serviceInstalled = $false
    }
}

if (-not $serviceInstalled -and $InstallService -eq "always") {
    throw "Required Supervisor autostart is not active; refusing detached fallback."
}
if (-not $serviceInstalled -or $InstallService -eq "never") {
    if ($InstallService -ne "never") { Write-Warning "Falling back to detached Supervisor." }
    try {
        Start-AdaosApiDetached -BindHost $ServeHost -BindPort $ServePort
        Write-Host "AdaOS API started as a detached process."
    }
    catch {
        Write-Warning "Failed to start adaos api serve as a detached process. Run in foreground:"
        Write-Host ("  .\\.venv\\Scripts\\python.exe -u -m adaos api serve --host {0} --port {1}" -f $ServeHost, $ServePort)
    }
}

$st = Wait-AdaosReady -TimeoutSec 120
if (-not $st -and ($envType -eq "dev" -or $InstallService -eq "always")) {
    Show-AutostartDiagnostics
    throw "Node did not become ready; inspect Supervisor status (use adaos start to resume an intentional stop)."
}
$deepLink = $null
$tgPairCode = $null
$ownerAuth = $null
if (-not $NoPairingOutput) {
    try {
        Write-Host "Generating Telegram pairing link..."
        $tg = Invoke-Adaos dev telegram 2>$null | Out-String
        if (-not [string]::IsNullOrWhiteSpace($tg)) {
            $codeLine = ($tg -split "`r?`n") | Where-Object { $_ -match "^\s*pair_code:\s*" } | Select-Object -First 1
            if ($codeLine) { $tgPairCode = ($codeLine -replace "^\s*pair_code:\s*", "").Trim() }
            $deepLine = ($tg -split "`r?`n") | Where-Object { $_ -match "^\s*deep_link:\s*" } | Select-Object -First 1
            if ($deepLine) { $deepLink = ($deepLine -replace "^\s*deep_link:\s*", "").Trim() }
        }
    }
    catch { }

    try {
        Write-Host "Generating Owner browser pairing code..."
        $ownerJson = Invoke-Adaos dev root login --print-only --json 2>$null | Out-String
        if (-not [string]::IsNullOrWhiteSpace($ownerJson)) {
            $ownerAuth = $ownerJson | ConvertFrom-Json
        }
    }
    catch { }
}
if ($st) {
    Write-Host ("READY: node_id={0} subnet_id={1} role={2} route={3} connected={4}" -f $st.node_id, $st.subnet_id, $st.role, $st.route_mode, $st.connected_to_hub) -ForegroundColor Green
}
else {
    Write-Warning "Node did not become ready in time. Check logs or run:"
    Write-Host ("  .\\.venv\\Scripts\\python.exe -m adaos node status --control http://{0}:{1}" -f $ServeHost, $ControlPort)
}

Write-Host ""
Write-Host "Bootstrap completed."
Write-Host ""
$clientBase = (& .\.venv\Scripts\python.exe -c "from adaos.services.settings import Settings; print(Settings.from_sources().app_base.rstrip('/'))")
Write-Host "Next steps:"
if ($deepLink) {
    Write-Host "  1) Telegram: open and confirm pairing:"
    Write-Host ("     {0}" -f $deepLink)
    if ($tgPairCode) { Write-Host ("     pair_code: {0}" -f $tgPairCode) }
    Show-QrIfAvailable -Text $deepLink
}
else {
    Write-Host "  1) Telegram pairing:"
    Write-Host "     .\\.venv\\Scripts\\python.exe -m adaos dev telegram"
}
Write-Host "  2) Owner browser:"
if ($ownerAuth -and $ownerAuth.verification_uri_complete) {
    Write-Host ("     Open: {0}" -f $ownerAuth.verification_uri_complete)
    Write-Host ("     user_code: {0}" -f $ownerAuth.user_code)
    Show-QrIfAvailable -Text $ownerAuth.verification_uri_complete
}
elseif ($ownerAuth -and $ownerAuth.verification_uri) {
    Write-Host ("     Open: {0}" -f $ownerAuth.verification_uri)
    Write-Host ("     user_code: {0}" -f $ownerAuth.user_code)
    Show-QrIfAvailable -Text $ownerAuth.verification_uri
}
else {
    Write-Host "     .\\.venv\\Scripts\\python.exe -m adaos dev root login"
    Write-Host "     Then open ${clientBase}/?intent=connect.register and enter the code."
}
Write-Host "  3) Start/stop/restart AdaOS API:"
Write-Host ("     Start (foreground): .\\.venv\\Scripts\\python.exe -m adaos start --foreground --host {0} --port {1}" -f $ServeHost, $ServePort)
Write-Host "     Stop:              .\\.venv\\Scripts\\python.exe -m adaos api stop"
Write-Host "     Restart:           .\\.venv\\Scripts\\python.exe -m adaos api restart"
Write-Host "  4) Web UI:"
Write-Host "     Open ${clientBase}/ and connect to your local node (ports 8777/8778)."
if ($st -and $st.role -eq "member") {
    Write-Host "  5) Member → hub connectivity:"
    Write-Host ("     connected_to_hub={0}" -f $st.connected_to_hub)
    Write-Host "     Details: .\\.venv\\Scripts\\python.exe -m adaos node status"
}
Write-Host ""
Write-Host "Docs:"
Write-Host "  https://inimatic.github.io/adaos/"
Show-OptionalModulesNote
if (-not (Get-Command qrencode -ErrorAction SilentlyContinue)) {
    Write-Host ""
    Write-Host "Tip: install 'qrencode' to show QR codes in terminal."
}
