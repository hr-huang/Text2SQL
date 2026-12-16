# Requires Windows PowerShell 5.1 or PowerShell 7.
param(
    [switch]$LocalUv
)

$ErrorActionPreference = 'Stop'
$toolsDir = if ($env:TEXT2SQL_TOOLS_DIR) { $env:TEXT2SQL_TOOLS_DIR } else { Join-Path $PSScriptRoot '.tools' }
$localUvPath = Join-Path $toolsDir 'uv.exe'

function Install-ProjectUv {
    $version = '0.12.18'
    $architecture = [System.Runtime.InteropServices.RuntimeInformation]::OSArchitecture.ToString()
    $platforms = @{
        X64 = @{
            Wheel = 'https://files.pythonhosted.org/packages/86/b3/5f33b9bad8cb875ed547ef8aa403d423a2610f23f619f687308761dd02e1/uv-0.12.18-py3-none-win_amd64.whl'
            SHA256 = '0a3c4e415515bd4c24c7516523d9042a2957ce716423e193f8b2be9fb8773340'
        }
        Arm64 = @{
            Wheel = 'https://files.pythonhosted.org/packages/fc/f2/178a7353ba2426a275dc6815a276628ef00912a972d71666ca7f6bb93bb9/uv-0.12.18-py3-none-win_arm64.whl'
            SHA256 = '4f9769cf34558a026ff9b8e04cdf9d25c16fe3d61f35956daf6548f2b0379ff0'
        }
    }
    $platform = $platforms[$architecture]
    if (-not $platform) { throw "Install uv manually for $architecture." }
    New-Item -ItemType Directory -Path $toolsDir -Force | Out-Null
    $archiveFile = Join-Path $toolsDir "uv-$version-$([guid]::NewGuid()).whl"
    $stagedUv = "$archiveFile.exe"
    try {
        Write-Host "Downloading uv $version for $architecture"
        $curl = Get-Command curl.exe -CommandType Application -ErrorAction SilentlyContinue
        if ($curl) {
            # Retry the remaining bytes if a slow connection interrupts the download.
            for ($attempt = 1; $attempt -le 3; $attempt++) {
                & $curl.Source -fsSL --continue-at - --connect-timeout 20 --max-time 300 $platform.Wheel -o $archiveFile
                if ($LASTEXITCODE -eq 0) { break }
            }
            if ($LASTEXITCODE -ne 0) { throw "uv download failed with exit code $LASTEXITCODE." }
        }
        else {
            Invoke-WebRequest -Uri $platform.Wheel -OutFile $archiveFile -UseBasicParsing -TimeoutSec 420
        }
        if ((Get-FileHash -LiteralPath $archiveFile -Algorithm SHA256).Hash -ne $platform.SHA256) {
            throw 'The downloaded uv wheel failed SHA-256 verification.'
        }
        Add-Type -AssemblyName System.IO.Compression.FileSystem
        $archive = [System.IO.Compression.ZipFile]::OpenRead($archiveFile)
        try {
            $entry = $archive.Entries | Where-Object { $_.FullName -like '*.data/scripts/uv.exe' } | Select-Object -First 1
            if (-not $entry) { throw 'The uv executable is missing from the wheel.' }
            [System.IO.Compression.ZipFileExtensions]::ExtractToFile($entry, $stagedUv)
        }
        finally { $archive.Dispose() }
        Move-Item -LiteralPath $stagedUv -Destination $localUvPath -Force
    }
    finally {
        if (Test-Path -LiteralPath $archiveFile) { Remove-Item -LiteralPath $archiveFile }
        if (Test-Path -LiteralPath $stagedUv) { Remove-Item -LiteralPath $stagedUv }
    }
}

Push-Location -LiteralPath $PSScriptRoot
try {
    $uvCommand = Get-Command uv.exe -CommandType Application -ErrorAction SilentlyContinue
    $compatibleUv = $false
    if ($uvCommand -and -not $LocalUv) {
        $versionOutput = & $uvCommand.Source --version
        $compatibleUv = $LASTEXITCODE -eq 0 -and $versionOutput -match '^uv (\d+\.\d+\.\d+)' -and
            [version]$Matches[1] -ge [version]'0.12.18'
    }
    if ($compatibleUv) {
        $uvPath = $uvCommand.Source
    }
    else {
        if (-not (Test-Path -LiteralPath $localUvPath -PathType Leaf)) {
            Install-ProjectUv
        }
        $uvPath = $localUvPath
    }
    if (-not $env:UV_CACHE_DIR) { $env:UV_CACHE_DIR = Join-Path $toolsDir 'cache' }
    if (-not $env:UV_PYTHON_INSTALL_DIR) { $env:UV_PYTHON_INSTALL_DIR = Join-Path $toolsDir 'python' }
    & $uvPath sync --locked
    if ($LASTEXITCODE -ne 0) { throw "uv sync failed with exit code $LASTEXITCODE." }
    if (-not (Test-Path -LiteralPath 'data/ecommerce.db')) {
        & $uvPath run --no-sync python scripts/init_ecommerce_db.py
        if ($LASTEXITCODE -ne 0) { throw "Demo database setup failed with exit code $LASTEXITCODE." }
    }
    if (-not (Test-Path -LiteralPath '.env')) {
        Copy-Item -LiteralPath '.env.example' -Destination '.env'
    }
    $displayPath = if ($uvPath -eq $localUvPath) { $localUvPath } else { 'uv' }
    Write-Host "Ready. Start with: & '$displayPath' run --no-sync python -m app.main"
}
finally { Pop-Location }
