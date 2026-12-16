[CmdletBinding()]
param(
    [Parameter(Mandatory = $true)]
    [ValidateSet('Portable', 'Installer')]
    [string]$Target,
    [switch]$RefreshDependencies
)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'
$Root = Split-Path -Parent $PSScriptRoot
$Local = Join-Path $Root 'local-only'
$AppVersion = '0.1.3'
$VenvPython = Join-Path $Local 'venv\Scripts\python.exe'
$Lock = $null
$OriginalDirectory = Get-Location
$EnvironmentNames = @('PIP_CACHE_DIR', 'PIP_DISABLE_PIP_VERSION_CHECK', 'PYINSTALLER_CONFIG_DIR', 'PYTHONPYCACHEPREFIX', 'TEMP', 'TMP')
$PreviousEnvironment = @{}
foreach ($Name in $EnvironmentNames) { $PreviousEnvironment[$Name] = [Environment]::GetEnvironmentVariable($Name, 'Process') }

function Invoke-Checked {
    param([string]$Executable, [string[]]$Arguments)
    & $Executable @Arguments
    if ($LASTEXITCODE -ne 0) { throw "Command failed (exit $LASTEXITCODE): $Executable $($Arguments -join ' ')" }
}

function Test-BuildPython {
    param([string]$Executable, [string[]]$Prefix = @())
    & $Executable @Prefix -I -c "import sys,struct; sys.exit(0 if sys.version_info[:2] == (3,12) and struct.calcsize('P') == 8 else 1)" 2>$null
    return ($LASTEXITCODE -eq 0)
}

function Find-Iscc {
    if ($env:ISCC_EXE) {
        if (-not (Test-Path -LiteralPath $env:ISCC_EXE -PathType Leaf)) { throw 'ISCC_EXE must point to an existing ISCC.exe.' }
        return (Resolve-Path -LiteralPath $env:ISCC_EXE).Path
    }
    $Candidates = @((Join-Path $Local 'tools\inno\ISCC.exe'))
    $Command = Get-Command ISCC.exe -ErrorAction SilentlyContinue
    if ($Command) { $Candidates += $Command.Source }
    foreach ($Base in @(${env:ProgramFiles(x86)}, $env:ProgramFiles, (Join-Path $env:LOCALAPPDATA 'Programs'), 'D:\software')) {
        if ($Base) {
            foreach ($Version in @('7', '6')) { $Candidates += Join-Path $Base "Inno Setup $Version\ISCC.exe" }
        }
    }
    foreach ($Candidate in $Candidates) {
        if (Test-Path -LiteralPath $Candidate -PathType Leaf) { return $Candidate }
    }
    return $null
}

try {
    if ($env:OS -ne 'Windows_NT') { throw 'Build on 64-bit Windows with Python 3.12.' }
    Set-Location -LiteralPath $Root
    foreach ($Directory in @('build', 'cache\pip', 'cache\pyinstaller', 'cache\pycache', 'temp', 'releases')) {
        New-Item -ItemType Directory -Path (Join-Path $Local $Directory) -Force | Out-Null
    }
    try {
        $Lock = [IO.File]::Open((Join-Path $Local 'build\build.lock'), [IO.FileMode]::OpenOrCreate, [IO.FileAccess]::ReadWrite, [IO.FileShare]::None)
    } catch { throw 'Another PaperLoom package build is running. Wait for it to finish.' }
    $env:PIP_CACHE_DIR = Join-Path $Local 'cache\pip'
    $env:PIP_DISABLE_PIP_VERSION_CHECK = '1'
    $env:PYINSTALLER_CONFIG_DIR = Join-Path $Local 'cache\pyinstaller'
    $env:PYTHONPYCACHEPREFIX = Join-Path $Local 'cache\pycache'
    $env:TEMP = Join-Path $Local 'temp'
    $env:TMP = $env:TEMP

    $Iscc = $null
    if ($Target -eq 'Installer') {
        $Iscc = Find-Iscc
        if (-not $Iscc) {
            throw 'Inno Setup compiler not found. Set ISCC_EXE to an existing ISCC.exe (or place a pre-approved compiler at local-only\tools\inno\ISCC.exe). Downloaded installers/compilers are never executed automatically.'
        }
    }

    foreach ($Required in @('main.py', 'paperloom', 'assets\icon.ico', 'assets\fonts\NotoSerifCJKsc-Regular.otf', 'assets\fonts\OFL.txt', 'assets\fonts\README.md', 'requirements.txt', 'README.md', 'CHANGELOG.md', 'THIRD_PARTY_NOTICES.md')) {
        if (-not (Test-Path -LiteralPath (Join-Path $Root $Required))) { throw "Missing project input: $Required. Finish the application code before building." }
    }

    if (-not (Test-Path -LiteralPath $VenvPython)) {
        $BasePython = $null
        $PythonPrefix = @()
        if ($env:PYTHON_EXE) {
            if (-not (Test-Path -LiteralPath $env:PYTHON_EXE -PathType Leaf) -or -not (Test-BuildPython $env:PYTHON_EXE)) {
                throw 'PYTHON_EXE must be the full path to 64-bit Python 3.12.'
            }
            $BasePython = $env:PYTHON_EXE
        } else {
            $Launcher = Get-Command py.exe -ErrorAction SilentlyContinue
            if ($Launcher -and (Test-BuildPython $Launcher.Source @('-3.12'))) {
                $BasePython = $Launcher.Source
                $PythonPrefix = @('-3.12')
            }
            if (-not $BasePython) {
                $PythonCommand = Get-Command python.exe -ErrorAction SilentlyContinue
                if ($PythonCommand -and (Test-BuildPython $PythonCommand.Source)) { $BasePython = $PythonCommand.Source }
            }
        }
        if (-not $BasePython) { throw 'Python 3.12 x64 is required only on the build PC. Install it or set PYTHON_EXE to its full path. End-user packages do not need Python.' }
        Invoke-Checked $BasePython ($PythonPrefix + @('-I', '-m', 'venv', (Join-Path $Local 'venv')))
    }
    if (-not (Test-BuildPython $VenvPython)) { throw 'local-only\venv is not a working Python 3.12 x64 environment. Move it aside and retry; it will not be deleted automatically.' }

    $Requirements = Join-Path $Root 'requirements.txt'
    $DependencyKey = (Get-FileHash -LiteralPath $Requirements -Algorithm SHA256).Hash + '|pyinstaller=6.16.0|python=3.12-x64'
    $Stamp = Join-Path $Local 'build\dependencies.stamp'
    $InstalledKey = if (Test-Path -LiteralPath $Stamp) { [IO.File]::ReadAllText($Stamp).Trim() } else { '' }
    if ($RefreshDependencies -or $InstalledKey -ne $DependencyKey) {
        Invoke-Checked $VenvPython @('-I', '-m', 'pip', 'install', '--require-virtualenv', '-r', $Requirements, 'pyinstaller==6.16.0')
        Invoke-Checked $VenvPython @('-I', '-m', 'pip', 'check')
        [IO.File]::WriteAllText($Stamp, $DependencyKey, [Text.Encoding]::ASCII)
    }
    Invoke-Checked $VenvPython @('-I', '-c', "import PyInstaller; assert PyInstaller.__version__ == '6.16.0', 'Re-run with -RefreshDependencies'")

    $Dist = Join-Path $Local 'build\dist'
    $Work = Join-Path $Local 'build\pyinstaller'
    Invoke-Checked $VenvPython @('-I', '-X', "pycache_prefix=$env:PYTHONPYCACHEPREFIX", '-m', 'PyInstaller', '--noconfirm', '--clean', '--distpath', $Dist, '--workpath', $Work, (Join-Path $PSScriptRoot 'paperloom.spec'))
    $Bundle = Join-Path $Dist 'PaperLoom'
    Invoke-Checked $VenvPython @('-I', (Join-Path $PSScriptRoot 'package.py'), 'notices', $Bundle, $Root)
    $Marker = Join-Path $Bundle 'portable.flag'
    $Release = Join-Path $Local 'releases'
    if ($Target -eq 'Portable') {
        [IO.File]::WriteAllText($Marker, "PaperLoom portable mode`r`n", [Text.Encoding]::ASCII)
        $Output = Join-Path $Release "PaperLoom-$AppVersion-portable.zip"
        Invoke-Checked $VenvPython @('-I', (Join-Path $PSScriptRoot 'package.py'), 'zip', $Bundle, $Output)
    } else {
        if (Test-Path -LiteralPath $Marker) { Remove-Item -LiteralPath $Marker }
        Invoke-Checked $VenvPython @('-I', (Join-Path $PSScriptRoot 'package.py'), 'verify', $Bundle)
        Invoke-Checked $Iscc @("/DAppVersion=$AppVersion", "/DBundleDir=$Bundle", "/DReleaseDir=$Release", "/DProjectDir=$Root", (Join-Path $PSScriptRoot 'installer.iss'))
        $Output = Join-Path $Release "PaperLoom-$AppVersion-setup.exe"
        if (-not (Test-Path -LiteralPath $Output -PathType Leaf)) { throw 'ISCC did not produce the expected installer.' }
    }
    Write-Host "`nPackage ready: $Output" -ForegroundColor Green
} catch {
    Write-Error -Message $_ -ErrorAction Continue
    exit 1
} finally {
    if ($Lock) { $Lock.Dispose() }
    foreach ($Name in $EnvironmentNames) { [Environment]::SetEnvironmentVariable($Name, $PreviousEnvironment[$Name], 'Process') }
    Set-Location -LiteralPath $OriginalDirectory
}
