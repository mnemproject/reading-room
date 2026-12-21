# Set up the Reading Room on this machine (Windows). Safe to run again: it reuses .venv and
# reinstalls in place.
#
# Everything comes from this folder: the archivist packages the room runs on are vendored at
# vendor\mnem-archivist (the commit is in vendor\VENDORED.json), so no access to the mnem-archivist
# repo is needed.
#
# If PowerShell refuses to run scripts, run it as:
#     powershell -ExecutionPolicy Bypass -File setup.ps1
# or double-click setup.cmd, which does exactly that.

$ErrorActionPreference = "Stop"
Set-Location -LiteralPath $PSScriptRoot

# A slow PyPI read otherwise surfaces as a resolver "conflict". Overridable.
if (-not $env:PIP_DEFAULT_TIMEOUT) { $env:PIP_DEFAULT_TIMEOUT = "60" }

function Say([string]$text) { Write-Host ""; Write-Host "== $text" }

function Invoke-Checked([string]$exe, [string[]]$arguments) {
    & $exe @arguments
    if ($LASTEXITCODE -ne 0) { throw "$exe $($arguments -join ' ') failed (exit $LASTEXITCODE)" }
}

function Find-Python {
    $candidates = @(
        @{ Exe = "py"; Args = @("-3") },
        @{ Exe = "python"; Args = @() },
        @{ Exe = "python3"; Args = @() }
    )
    foreach ($c in $candidates) {
        if (-not (Get-Command $c.Exe -ErrorAction SilentlyContinue)) { continue }
        $probe = $c.Args + @("-c", "import sys; sys.exit(0 if sys.version_info >= (3, 11) else 1)")
        try {
            & $c.Exe @probe 2>$null | Out-Null
            if ($LASTEXITCODE -eq 0) { return $c }
        } catch { }
    }
    return $null
}

if (-not (Test-Path -LiteralPath (Join-Path $PSScriptRoot "vendor\mnem-archivist\services"))) {
    Write-Host "vendor\mnem-archivist is missing - this does not look like a full clone of the Reading Room." -ForegroundColor Red
    exit 1
}

$venvPython = Join-Path $PSScriptRoot ".venv\Scripts\python.exe"

if (-not (Test-Path -LiteralPath $venvPython)) {
    $py = Find-Python
    if ($null -eq $py) {
        Write-Host "Python 3.11 or newer was not found. Install it from https://www.python.org/downloads/ (tick 'Add python.exe to PATH') and run setup again." -ForegroundColor Red
        exit 1
    }
    Say "Creating .venv with $($py.Exe) $($py.Args -join ' ')"
    Invoke-Checked $py.Exe ($py.Args + @("-m", "venv", ".venv"))
} else {
    Say "Using the existing .venv"
}

$v = "vendor\mnem-archivist\services"
$w = "$v\_wheels"
Say "Installing mnem-core (the vendored wheel, by hash), the archivist packages (vendored) and the Reading Room"
Invoke-Checked $venvPython @("-m", "pip", "install", "--quiet", "--upgrade", "pip")
# mnem-core FIRST, from the vendored wheel only, checked against the sha256 in mnem-core.txt: content and
# mnembook declare mnem-core==<version>, which is on no public index. --no-deps: its three dependencies
# (blake3, cryptography, certifi) come with content, below.
if (-not (Test-Path -LiteralPath (Join-Path $PSScriptRoot "$w\mnem-core.txt"))) {
    Write-Host "$w\mnem-core.txt is missing - this does not look like a full clone of the Reading Room." -ForegroundColor Red
    exit 1
}
Invoke-Checked $venvPython @("-m", "pip", "install", "--quiet", "--no-index", "--find-links", $w, "--no-deps",
    "--require-hashes", "-r", "$w\mnem-core.txt")
Invoke-Checked $venvPython @("-m", "pip", "install", "--quiet",
    "-e", "$v\content[media]",
    "-e", "$v\mnembook",
    "-e", "$v\physical",
    "-e", "$v\bootstrap",
    "-e", "$v\index",
    "-e", "$v\intake",
    "substrate-interface>=1.7", "blake3", "qrcode")
Invoke-Checked $venvPython @("-m", "pip", "install", "--quiet", "-e", ".[test]")

Say "Checking each piece"
& $venvPython -m readingroom.preflight
if ($LASTEXITCODE -ne 0) {
    Write-Host ""
    Write-Host "A required check above did not pass. Run setup again; if it still fails, send this output to whoever shared the Reading Room with you." -ForegroundColor Red
    exit 1
}

& (Join-Path $PSScriptRoot ".venv\Scripts\readingroom.exe") --help | Out-Null
if ($LASTEXITCODE -ne 0) {
    Write-Host "readingroom.exe does not start. Send this output to whoever shared the Reading Room with you." -ForegroundColor Red
    exit 1
}

& (Join-Path $PSScriptRoot ".venv\Scripts\readingroom.exe") build-check   # one line about this build's age; never fails the setup
$global:LASTEXITCODE = 0

Say "Ready. Start the Reading Room with:"
Write-Host "    .venv\Scripts\readingroom.exe serve        # -> http://127.0.0.1:8377"
