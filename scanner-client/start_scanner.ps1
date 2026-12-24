$ErrorActionPreference = "Stop"

$ScannerDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$AppRoot = Join-Path $env:LOCALAPPDATA "CardScanner"
$DataDir = Join-Path $AppRoot "data"
$VenvDir = Join-Path $AppRoot "venv"
$ConfigDir = Join-Path $env:APPDATA "CardScanner"
$ConfigFile = Join-Path $ConfigDir "scanner.env.ps1"
$RequirementsFile = Join-Path $ScannerDir "scanner_requirements.txt"
$RequirementsStamp = Join-Path $VenvDir ".scanner-requirements.sha256"

New-Item -ItemType Directory -Force -Path $AppRoot, $DataDir, $ConfigDir | Out-Null

# Keep mutable databases, session cookies, and the Python environment outside
# the extracted application folder so upgrades do not overwrite user data.
if (-not (Test-Path -LiteralPath $ConfigFile)) {
    Copy-Item -LiteralPath (Join-Path $ScannerDir "scanner.env.ps1.example") -Destination $ConfigFile
    Write-Host "[CONFIG] Created $ConfigFile"
}

$env:MTG_SCANNER_DATA_DIR = $DataDir
$DefaultSessionFile = Join-Path $DataDir "scanner_session.json"
$env:MTG_SCANNER_SESSION_FILE = $DefaultSessionFile
$env:PYTHONUNBUFFERED = "1"

try {
    . $ConfigFile
}
catch {
    Write-Error "Could not load the PowerShell configuration file '$ConfigFile': $_"
    exit 1
}

if (-not $env:MTG_SCANNER_DATA_DIR) {
    $env:MTG_SCANNER_DATA_DIR = $DataDir
}
if (-not $env:MTG_SCANNER_SESSION_FILE -or $env:MTG_SCANNER_SESSION_FILE -eq $DefaultSessionFile) {
    $env:MTG_SCANNER_SESSION_FILE = Join-Path $env:MTG_SCANNER_DATA_DIR "scanner_session.json"
}

function Find-BasePython {
    if ($env:MTG_SCANNER_PYTHON -and (Test-Path -LiteralPath $env:MTG_SCANNER_PYTHON)) {
        return (Resolve-Path -LiteralPath $env:MTG_SCANNER_PYTHON).Path
    }

    $PyLauncher = Get-Command "py.exe" -ErrorAction SilentlyContinue
    if ($PyLauncher) {
        foreach ($Version in @("3.12", "3.11")) {
            $Candidate = & $PyLauncher.Source "-$Version" -c "import sys; print(sys.executable)" 2>$null
            if ($LASTEXITCODE -eq 0 -and $Candidate) {
                return ($Candidate | Select-Object -Last 1).Trim()
            }
        }
    }

    $PythonCommand = Get-Command "python.exe" -ErrorAction SilentlyContinue
    if ($PythonCommand) {
        $Candidate = & $PythonCommand.Source -c "import sys; print(sys.executable)" 2>$null
        if ($LASTEXITCODE -eq 0 -and $Candidate) {
            $VersionText = & $PythonCommand.Source -c "import sys; print(f'{sys.version_info.major}.{sys.version_info.minor}')"
            if ($LASTEXITCODE -eq 0 -and $VersionText -match '^(3\.11|3\.12)$') {
                return ($Candidate | Select-Object -Last 1).Trim()
            }
        }
    }

    return $null
}

$BasePython = Find-BasePython
if (-not $BasePython) {
    Write-Host ""
    Write-Host "Python 3.11 or 3.12 was not found." -ForegroundColor Red
    Write-Host "Install 64-bit Python from https://www.python.org/downloads/windows/"
    Write-Host "During setup, enable 'Add python.exe to PATH', then run this launcher again."
    Read-Host "Press Enter to close"
    exit 1
}

Write-Host "[PYTHON] Base interpreter: $BasePython"
$VenvPython = Join-Path $VenvDir "Scripts\python.exe"

if (-not (Test-Path -LiteralPath $VenvPython)) {
    Write-Host "[SETUP] Creating the CardScanner Python environment..."
    & $BasePython -m venv $VenvDir
    if ($LASTEXITCODE -ne 0) {
        throw "Python could not create the CardScanner virtual environment."
    }
}

if (-not (Test-Path -LiteralPath $VenvPython)) {
    throw "The virtual environment was not created at '$VenvPython'."
}

$RequirementsHash = (Get-FileHash -Algorithm SHA256 -LiteralPath $RequirementsFile).Hash.ToLowerInvariant()
$InstalledHash = if (Test-Path -LiteralPath $RequirementsStamp) {
    (Get-Content -Raw -LiteralPath $RequirementsStamp).Trim()
} else {
    ""
}

if ($RequirementsHash -ne $InstalledHash) {
    Write-Host "[SETUP] Installing/updating desktop scanner dependencies. This may take several minutes on first launch..."
    & $VenvPython -m pip install --upgrade pip
    if ($LASTEXITCODE -ne 0) {
        throw "Could not update pip in the CardScanner environment."
    }
    & $VenvPython -m pip install --upgrade -r $RequirementsFile
    if ($LASTEXITCODE -ne 0) {
        throw "Could not install scanner requirements. Check your internet connection and Python version."
    }
    Set-Content -LiteralPath $RequirementsStamp -Value $RequirementsHash -NoNewline -Encoding ASCII
}

Write-Host "[CAMERA] Windows cameras are detected through DirectShow and Media Foundation."
Write-Host "[DATA] User data: $env:MTG_SCANNER_DATA_DIR"
Write-Host "[CONFIG] Settings: $ConfigFile"
Write-Host "[START] Launching CardScanner Desktop..."

Push-Location $ScannerDir
try {
    & $VenvPython (Join-Path $ScannerDir "Scanner.py")
    if ($LASTEXITCODE -ne 0) {
        Write-Host ""
        Write-Host "CardScanner exited with code $LASTEXITCODE." -ForegroundColor Yellow
        Read-Host "Press Enter to close"
    }
}
finally {
    Pop-Location
}
