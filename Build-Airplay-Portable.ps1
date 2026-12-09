$ErrorActionPreference = "Stop"

# Project locations
$ProjectDir = "S:\! Projects\PC Airplay"
$PortableDir = Join-Path $ProjectDir "Portable"

# Select the Python source file to package
$SourceInput = Read-Host "Enter the full path to the Airplay .py file to compile (you can drag the file into this window)"
$SourceInput = $SourceInput.Trim().Trim('"').Trim("'")

if ([string]::IsNullOrWhiteSpace($SourceInput)) {
    throw "No Python script path was entered. Build cancelled."
}

try {
    $SourceFile = (Resolve-Path -LiteralPath $SourceInput -ErrorAction Stop).Path
} catch {
    throw "Python script not found: $SourceInput"
}

if ([IO.Path]::GetExtension($SourceFile) -ne ".py") {
    throw "The selected file is not a .py Python script: $SourceFile"
}

$DistDir = Join-Path $ProjectDir "dist\Airplay"
$BuildDir = Join-Path $ProjectDir "build\Airplay"

Write-Host "`n=== Build / Update Portable Airplay App ===" -ForegroundColor Cyan
Write-Host "Source file: $SourceFile" -ForegroundColor Gray
Write-Host "Output folder: $PortableDir" -ForegroundColor Gray

# Confirm the existing portable runtime is present before changing anything.
if (!(Test-Path $PortableDir)) {
    throw "Portable folder not found: $PortableDir"
}
if (!(Test-Path (Join-Path $PortableDir "open-airplay.exe"))) {
    throw "Portable\open-airplay.exe is missing. Build cancelled."
}
if (!(Test-Path (Join-Path $PortableDir "ffmpeg\ffmpeg.exe"))) {
    throw "Portable\ffmpeg\ffmpeg.exe is missing. Build cancelled."
}
if (!(Get-Command python -ErrorAction SilentlyContinue)) {
    throw "Python was not found in PATH. Install Python or add it to PATH."
}

Write-Host "[1/5] Checking Python syntax..." -ForegroundColor Cyan
python -m py_compile $SourceFile
if ($LASTEXITCODE -ne 0) {
    throw "Python syntax check failed. The Portable folder was not changed."
}

Write-Host "[2/5] Checking PyInstaller..." -ForegroundColor Cyan
python -m PyInstaller --version *> $null
if ($LASTEXITCODE -ne 0) {
    Write-Host "PyInstaller is not installed. Installing it..." -ForegroundColor Yellow
    python -m pip install --upgrade pyinstaller
    if ($LASTEXITCODE -ne 0) {
        throw "PyInstaller installation failed."
    }
}

Write-Host "[3/5] Compiling selected Python script..." -ForegroundColor Cyan
Push-Location $ProjectDir
try {
    if (Test-Path $DistDir) { Remove-Item $DistDir -Recurse -Force }
    if (Test-Path $BuildDir) { Remove-Item $BuildDir -Recurse -Force }

    python -m PyInstaller `
        --clean `
        --noconfirm `
        --onedir `
        --windowed `
        --name Airplay `
        --collect-all pyatv `
        --collect-all zeroconf `
        --distpath (Join-Path $ProjectDir "dist") `
        --workpath (Join-Path $ProjectDir "build") `
        $SourceFile

    if ($LASTEXITCODE -ne 0) {
        throw "PyInstaller compilation failed. The existing Portable app was not updated."
    }
} finally {
    Pop-Location
}

$BuiltExe = Join-Path $DistDir "Airplay.exe"
$BuiltInternal = Join-Path $DistDir "_internal"
if (!(Test-Path $BuiltExe)) { throw "Compilation output Airplay.exe was not created." }
if (!(Test-Path $BuiltInternal)) { throw "Compilation output _internal folder was not created." }

Write-Host "[4/5] Updating Portable folder..." -ForegroundColor Cyan
Copy-Item $BuiltExe (Join-Path $PortableDir "Airplay.exe") -Force

$PortableInternal = Join-Path $PortableDir "_internal"
if (Test-Path $PortableInternal) {
    Remove-Item $PortableInternal -Recurse -Force
}
Copy-Item $BuiltInternal $PortableInternal -Recurse -Force

Write-Host "[5/5] Verifying Portable folder..." -ForegroundColor Cyan
$Required = @(
    "Airplay.exe",
    "open-airplay.exe",
    "ffmpeg\ffmpeg.exe",
    "ffmpeg\ffprobe.exe",
    "_internal"
)
foreach ($Item in $Required) {
    if (!(Test-Path (Join-Path $PortableDir $Item))) {
        throw "Verification failed: $Item is missing."
    }
    Write-Host "[OK] $Item" -ForegroundColor Green
}

Write-Host "`nSUCCESS: Portable Airplay folder updated." -ForegroundColor Green
Write-Host "Compiled source: $SourceFile"
Write-Host "Updated app: $(Join-Path $PortableDir 'Airplay.exe')"
Write-Host "The existing open-airplay.exe and FFmpeg files were preserved."
