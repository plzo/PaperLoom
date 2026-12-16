[CmdletBinding()]
param([switch]$ExtractPortable)

# Default: download and verify only. Extraction is an explicit opt-in.
# Inno Setup 6.7.4's official isportable.iss disables uninstall registration,
# shortcuts and file associations for /PORTABLE=1. Never use normal installation
# as a fallback, and never omit /PORTABLE=1 from the extraction command.
Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'
$Root = Split-Path -Parent $PSScriptRoot
$Tools = Join-Path $Root 'local-only\tools'
$Destination = Join-Path $Tools 'inno'
$ExpectedHash = 'a549929319f9120716677c685535ca4671e4b937b5fdc87e2585f32d8eb30e8c'
$Url = 'https://github.com/jrsoftware/issrc/releases/download/is-6_7_4/innosetup-6.7.4.exe'
$PreviousTemp = $env:TEMP
$PreviousTmp = $env:TMP
$PreviousDirectory = Get-Location

try {
    Set-Location -LiteralPath $Root
    if ($ExtractPortable -and (Test-Path -LiteralPath (Join-Path $Destination 'ISCC.exe') -PathType Leaf)) {
        Write-Host "Existing local Inno compiler: $Destination\ISCC.exe"
        return
    }
    if ($ExtractPortable -and (Test-Path -LiteralPath $Destination)) {
        throw 'local-only\tools\inno already exists but has no ISCC.exe. Inspect or move it aside; it will not be overwritten.'
    }
    New-Item -ItemType Directory -Path $Tools -Force | Out-Null
    $DownloadDirectory = Join-Path $Tools ('download-inno-' + [guid]::NewGuid().ToString('N'))
    New-Item -ItemType Directory -Path $DownloadDirectory | Out-Null
    $Installer = Join-Path $DownloadDirectory 'innosetup-6.7.4.exe'
    [Net.ServicePointManager]::SecurityProtocol = [Net.ServicePointManager]::SecurityProtocol -bor [Net.SecurityProtocolType]::Tls12
    Write-Host 'Downloading the official Inno Setup distribution...'
    $Curl = Get-Command curl.exe -ErrorAction SilentlyContinue
    if ($Curl) {
        & $Curl.Source --fail --location --retry 2 --connect-timeout 20 --max-time 240 --output $Installer $Url
        if ($LASTEXITCODE -ne 0) { throw 'Official Inno download failed. An existing approved ISCC.exe can be supplied through ISCC_EXE.' }
    } else {
        Invoke-WebRequest -UseBasicParsing -Uri $Url -OutFile $Installer -TimeoutSec 240
    }
    $ActualHash = (Get-FileHash -LiteralPath $Installer -Algorithm SHA256).Hash.ToLowerInvariant()
    if ($ActualHash -ne $ExpectedHash) { throw "Inno SHA256 mismatch. Do not use the downloaded file: $Installer" }
    $Signature = Get-AuthenticodeSignature -LiteralPath $Installer
    if ($Signature.Status -ne 'Valid') { throw "Inno Authenticode validation failed ($($Signature.Status)). No executable was run." }
    Write-Host "Verified SHA256 and Authenticode: $($Signature.SignerCertificate.Subject)"
    if (-not $ExtractPortable) {
        Write-Host "Download retained without executing: $Installer"
        Write-Host 'To prepare a project-local portable compiler after approval, rerun with -ExtractPortable.'
        return
    }

    $UnpackDirectory = Join-Path $Tools ('unpack-inno-' + [guid]::NewGuid().ToString('N'))
    New-Item -ItemType Directory -Path $UnpackDirectory | Out-Null
    $TempDirectory = Join-Path $Root 'local-only\temp'
    New-Item -ItemType Directory -Path $TempDirectory -Force | Out-Null
    $env:TEMP = $TempDirectory
    $env:TMP = $TempDirectory
    $LogFile = Join-Path $DownloadDirectory 'portable-extraction.log'
    $Arguments = @('/PORTABLE=1', '/CURRENTUSER', '/VERYSILENT', '/SUPPRESSMSGBOXES', '/NORESTART', '/SP-', '/NOICONS', '/TASKS=""', "/DIR=`"$UnpackDirectory`"", "/LOG=`"$LogFile`"")
    # Run from trusted project root, never a download or unpack directory.
    $Process = Start-Process -FilePath $Installer -ArgumentList $Arguments -WorkingDirectory $Root -Wait -PassThru
    if ($Process.ExitCode -ne 0) { throw "Inno portable extraction failed (exit $($Process.ExitCode)); see $LogFile. No normal installation is attempted." }
    if (-not (Test-Path -LiteralPath (Join-Path $UnpackDirectory 'ISCC.exe') -PathType Leaf)) { throw "Portable extraction produced no ISCC.exe; inspect $UnpackDirectory." }
    if (Test-Path -LiteralPath (Join-Path $UnpackDirectory 'unins000.exe')) { throw 'Unexpected uninstaller in portable output; extraction was not accepted as portable.' }
    @{
        version = '6.7.4'
        source = $Url
        installer_sha256 = $ActualHash
        signer = $Signature.SignerCertificate.Subject
        mode = '/PORTABLE=1 /CURRENTUSER /NOICONS'
    } | ConvertTo-Json | Set-Content -LiteralPath (Join-Path $UnpackDirectory 'paperloom-tool-origin.json') -Encoding UTF8
    Move-Item -LiteralPath $UnpackDirectory -Destination $Destination
    Write-Host "Portable compiler ready: $Destination\ISCC.exe"
} finally {
    $env:TEMP = $PreviousTemp
    $env:TMP = $PreviousTmp
    Set-Location -LiteralPath $PreviousDirectory
}
