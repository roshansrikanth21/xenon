<#
.SYNOPSIS
  One-step Xenon install for Windows 11: venv, every extra, the `xenon`
  command, a health check, and (optionally) the orb at sign-in.

.EXAMPLE
  powershell -ExecutionPolicy Bypass -File scripts\install.ps1
  powershell -ExecutionPolicy Bypass -File scripts\install.ps1 -Startup -Extras "uia,capture,orb,voice"

.NOTES
  Safe to re-run: an existing .venv is reused and packages are upgraded in place.
  Never asks for, prints or stores API keys; put those in your user environment
  (see .env.example). Nothing is written outside this folder except the Startup
  shortcut when -Startup is given (remove it with `xenon orb --startup off`).
#>
param(
    [string]$Extras = "uia,capture,orb,music,voice",
    [switch]$Startup,
    [switch]$SkipCheck
)
$ErrorActionPreference = "Stop"
$root = Split-Path -Parent $PSScriptRoot
Set-Location $root

function Find-Python {
    # The py launcher knows every installed version; fall back to python on PATH.
    foreach ($cand in @(@("py", "-3.12"), @("py", "-3.11"), @("python"))) {
        $exe = $cand[0]; $rest = @($cand | Select-Object -Skip 1)
        if (-not (Get-Command $exe -ErrorAction SilentlyContinue)) { continue }
        $ver = & $exe @rest -c "import sys; print('%d.%d' % sys.version_info[:2])" 2>$null
        if ($LASTEXITCODE -eq 0 -and $ver -and [version]$ver -ge [version]"3.11") { return ,(@($exe) + $rest) }
    }
    throw "Python 3.11 or newer was not found. Install it from python.org (tick 'Add to PATH'), then run this again."
}

$venvPy = Join-Path $root ".venv\Scripts\python.exe"
if (-not (Test-Path $venvPy)) {
    $py = Find-Python
    Write-Host "Creating .venv with $($py -join ' ')"
    $exe = $py[0]; $rest = @($py | Select-Object -Skip 1)
    & $exe @rest -m venv .venv
    if ($LASTEXITCODE -ne 0) { throw "Could not create the virtual environment." }
} else {
    Write-Host "Reusing .venv"
}

Write-Host "Installing Xenon with extras: $Extras"
& $venvPy -m pip install --upgrade pip --quiet
& $venvPy -m pip install -e ".[$Extras]" --quiet
if ($LASTEXITCODE -ne 0) { throw "pip install failed (see the messages above)." }

$xenon = Join-Path $root ".venv\Scripts\xenon.exe"
if (-not (Test-Path $xenon)) { throw "The xenon command was not created; the install is incomplete." }
Write-Host "Installed: $xenon"

if (-not $SkipCheck) {
    Write-Host ""
    Write-Host "Read-only hardware check (opens nothing, changes nothing):"
    & $xenon verify
}

if ($Startup) {
    & $xenon orb --startup on
}

Write-Host ""
Write-Host "Done. Start the orb with:  $xenon orb"
Write-Host "Model keys: set GROQ_API_KEY (or another provider from .env.example) in your user environment."
if (-not $Startup) { Write-Host "Start at sign-in later with:  $xenon orb --startup on" }
