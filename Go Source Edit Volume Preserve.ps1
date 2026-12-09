
$ErrorActionPreference = "Stop"

$ProjectDir = "S:\! Projects\PC Airplay\open-airplay"
$PortableDir = "S:\! Projects\PC Airplay\Portable"
$SourceFile = Join-Path $ProjectDir "internal\airplay\mirror.go"
$OutputExe = Join-Path $PortableDir "open-airplay.exe"

Write-Host "`n=== AirPlay Volume Protection Build ===" -ForegroundColor Cyan

if (!(Test-Path $SourceFile)) {
    throw "mirror.go not found."
}

if (!(Test-Path (Join-Path $ProjectDir "go.mod"))) {
    throw "Go project not found."
}

if (!(Get-Command go -ErrorAction SilentlyContinue)) {
    throw "Go is not installed or not in PATH."
}

$Source = Get-Content $SourceFile -Raw

# Verify startup volume protection
if ($Source -notmatch "AIRPLAY_PRESERVE_RECEIVER_VOLUME") {
    throw "Volume protection marker is missing. Build cancelled."
}

# Verify SetAudioMuted is disabled
$MutePattern = '(?s)func\s+\(s\s+\*MirrorSession\)\s+SetAudioMuted\(muted bool\)\s+error\s*\{(.*?)\n\}'

$MuteMatch = [regex]::Match($Source, $MutePattern)

if (!$MuteMatch.Success -or $MuteMatch.Groups[1].Value -notmatch 'return nil') {
    throw "SetAudioMuted is not patched. Build cancelled."
}

# Verify audioVolumeBody has no callers
$WithoutDefinition = [regex]::Replace(
    $Source,
    '(?s)func\s+audioVolumeBody\(muted bool\)\s+\[\]byte\s*\{.*?\n\}',
    ''
)

if ($WithoutDefinition -match 'audioVolumeBody\s*\(') {
    throw "Found an audioVolumeBody caller. Review source before building."
}

Write-Host "[1/4] Volume protection verified." -ForegroundColor Green

# Back up source
$Backup = "$SourceFile.backup_$(Get-Date -Format 'yyyyMMdd_HHmmss')"
Copy-Item $SourceFile $Backup

Write-Host "[2/4] Source backup created." -ForegroundColor Green

# Format and build
Push-Location $ProjectDir

try {
    gofmt -w $SourceFile

    Write-Host "[3/4] Compiling open-airplay.exe..." -ForegroundColor Cyan

    go build -trimpath -ldflags="-s -w" -o $OutputExe .\cmd\open-airplay

    if ($LASTEXITCODE -ne 0) {
        throw "Go build failed."
    }
}
finally {
    Pop-Location
}

if (!(Test-Path $OutputExe)) {
    throw "Executable was not created."
}

Write-Host "`nSUCCESS: Volume-protected executable built." -ForegroundColor Green
Write-Host $OutputExe
Write-Host "Backup: $Backup"
