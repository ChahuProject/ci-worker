# Generic Windows Interactive Desktop Environment Provisioner for GitHub Actions Runners
#
# Sets up a high-resolution, dual-monitor, Vulkan 1.3-capable interactive Windows desktop
# inside GitHub-hosted Windows runners (e.g., windows-2025) without rebooting:
#   1. Mesa3D Windows Lavapipe software Vulkan 1.3 ICD (registered in HKLM Khronos Drivers)
#   2. Virtual Display Driver (IDD) adding a real 1920x1080@60Hz secondary monitor (\\.\DISPLAY2)
#   3. Cached ffmpeg.exe (gyan.dev essentials) + Python Pillow for screen recording & collages
#   4. Cached TightVNC Server (application mode) + noVNC static frontend for on-demand Web VNC
#
# Idempotent and cache-friendly: point -CacheDir at an actions/cache directory to avoid
# re-downloading binaries on subsequent runs.

param(
    [switch]$EnableLavapipe = $true,
    [switch]$EnableVdd = $true,
    [switch]$EnableRecording = $true,
    [switch]$EnableWebVnc = $true,
    [string]$MesaVersion = "26.3.1",
    [string]$VddVersion = "26.12.3",
    [string]$NefconVersion = "1.21.1",
    [string]$TightVncVersion = "2.8.85",
    [string]$NoVncVersion = "1.5.0",
    [string]$CacheDir = ""
)

$ErrorActionPreference = "Stop"

if (-not $CacheDir) {
    $CacheDir = Join-Path $env:TEMP "ci-win-desktop-cache"
}
New-Item -ItemType Directory -Path $CacheDir -Force | Out-Null

function Invoke-DownloadWithRetry {
    param([string]$Url, [string]$OutFile)
    & curl.exe -fsSL --retry 4 --retry-all-errors --retry-delay 3 -o $OutFile $Url
    if ($LASTEXITCODE -ne 0) {
        throw "Download failed ($Url), exit code: $LASTEXITCODE"
    }
}

# 1. Mesa3D Windows Lavapipe Vulkan 1.3 ICD
if ($EnableLavapipe) {
    $mesaDir = Join-Path $CacheDir "mesa-lavapipe-$MesaVersion"
    $icd = $null
    if (Test-Path -LiteralPath $mesaDir) {
        $icd = Get-ChildItem -Path $mesaDir -Filter "lvp_icd.x86_64.json" -Recurse -File -ErrorAction SilentlyContinue | Select-Object -First 1
    }
    if (-not $icd) {
        New-Item -ItemType Directory -Path $mesaDir -Force | Out-Null
        $archive = Join-Path $CacheDir "mesa3d-$MesaVersion-release-msvc.7z"
        $url = "https://github.com/pal1000/mesa-dist-win/releases/download/$MesaVersion/mesa3d-$MesaVersion-release-msvc.7z"
        Write-Host "==> Downloading Mesa3D Windows Lavapipe $MesaVersion..."
        Invoke-DownloadWithRetry -Url $url -OutFile $archive
        $sevenZip = Get-Command 7z -ErrorAction Stop
        & $sevenZip.Source x $archive "-o$mesaDir" -y | Out-Null
        if ($LASTEXITCODE -ne 0) {
            throw "7z extraction failed for $archive, exit code: $LASTEXITCODE"
        }
        Remove-Item -LiteralPath $archive -Force -ErrorAction SilentlyContinue
        $icd = Get-ChildItem -Path $mesaDir -Filter "lvp_icd.x86_64.json" -Recurse -File -ErrorAction SilentlyContinue | Select-Object -First 1
        if (-not $icd) {
            throw "lvp_icd.x86_64.json not found under $mesaDir"
        }
    }

    $icdPath = $icd.FullName
    $mesaBinDir = $icd.DirectoryName

    # Elevated Windows runners ignore VK_ICD_FILENAMES/VK_DRIVER_FILES unless registered in HKLM
    $vkDriversKey = "HKLM:\SOFTWARE\Khronos\Vulkan\Drivers"
    if (-not (Test-Path -LiteralPath $vkDriversKey)) {
        New-Item -Path $vkDriversKey -Force | Out-Null
    }
    New-ItemProperty -Path $vkDriversKey -Name $icdPath -Value 0 -PropertyType DWord -Force | Out-Null

    $env:VK_ICD_FILENAMES = $icdPath
    $env:VK_DRIVER_FILES = $icdPath
    $env:PATH = "$mesaBinDir;$env:PATH"

    if ($env:GITHUB_ENV) {
        Add-Content -Path $env:GITHUB_ENV -Value "VK_ICD_FILENAMES=$icdPath"
        Add-Content -Path $env:GITHUB_ENV -Value "VK_DRIVER_FILES=$icdPath"
    }
    if ($env:GITHUB_PATH) {
        Add-Content -Path $env:GITHUB_PATH -Value $mesaBinDir
    }
    Write-Host "==> Registered Mesa3D Lavapipe ICD: $icdPath"
}

# 2. Virtual Display Driver (IDD) for 1920x1080@60Hz secondary monitor
if ($EnableVdd) {
    $vddDir = Join-Path $CacheDir "vdd-$VddVersion"
    $inf = $null
    if (Test-Path -LiteralPath $vddDir) {
        $inf = Get-ChildItem -Path $vddDir -Filter "*.inf" -Recurse -File -ErrorAction SilentlyContinue | Select-Object -First 1
    }
    if (-not $inf) {
        New-Item -ItemType Directory -Path $vddDir -Force | Out-Null
        $vddZip = Join-Path $CacheDir "VirtualDisplayDriver-x64-$VddVersion.zip"
        $vddUrl = "https://github.com/VirtualDrivers/Virtual-Display-Driver/releases/download/$VddVersion/VirtualDisplayDriver-x64.Driver.Only.zip"
        Write-Host "==> Downloading Virtual Display Driver $VddVersion..."
        Invoke-DownloadWithRetry -Url $vddUrl -OutFile $vddZip
        Expand-Archive -Path $vddZip -DestinationPath $vddDir -Force
        Remove-Item -LiteralPath $vddZip -Force -ErrorAction SilentlyContinue
        $inf = Get-ChildItem -Path $vddDir -Filter "*.inf" -Recurse -File -ErrorAction SilentlyContinue | Select-Object -First 1
        if (-not $inf) {
            throw "No .inf file found under $vddDir"
        }
    }

    $nefDir = Join-Path $CacheDir "nefcon-$NefconVersion"
    $nefcon = $null
    if (Test-Path -LiteralPath $nefDir) {
        $nefcon = Get-ChildItem -Path $nefDir -Filter "nefconc.exe" -Recurse -File -ErrorAction SilentlyContinue |
            Where-Object { $_.FullName -match "x64" } | Select-Object -First 1
    }
    if (-not $nefcon) {
        New-Item -ItemType Directory -Path $nefDir -Force | Out-Null
        $nefZip = Join-Path $CacheDir "nefcon-$NefconVersion.zip"
        $nefUrl = "https://github.com/nefarius/nefcon/releases/download/v$NefconVersion/nefcon_v$NefconVersion.zip"
        Write-Host "==> Downloading nefcon v$NefconVersion..."
        Invoke-DownloadWithRetry -Url $nefUrl -OutFile $nefZip
        Expand-Archive -Path $nefZip -DestinationPath $nefDir -Force
        Remove-Item -LiteralPath $nefZip -Force -ErrorAction SilentlyContinue
        $nefcon = Get-ChildItem -Path $nefDir -Filter "nefconc.exe" -Recurse -File -ErrorAction SilentlyContinue |
            Where-Object { $_.FullName -match "x64" } | Select-Object -First 1
        if (-not $nefcon) {
            $nefcon = Get-ChildItem -Path $nefDir -Filter "nefconc.exe" -Recurse -File -ErrorAction Stop | Select-Object -First 1
        }
    }

    # Trust the signer certificate embedded in MttVDD.cat
    $cat = Get-ChildItem -Path $vddDir -Filter "*.cat" -Recurse -File -ErrorAction SilentlyContinue | Select-Object -First 1
    if ($cat) {
        $sig = Get-AuthenticodeSignature $cat.FullName
        if ($sig.SignerCertificate) {
            $cerPath = Join-Path $vddDir "vdd_signer.cer"
            [System.IO.File]::WriteAllBytes(
                $cerPath,
                $sig.SignerCertificate.Export([System.Security.Cryptography.X509Certificates.X509ContentType]::Cert)
            )
            certutil -addstore -f root $cerPath | Out-Null
            certutil -addstore -f TrustedPublisher $cerPath | Out-Null
        }
    }

    # Stage vdd_settings.xml if provided
    $xml = Get-ChildItem -Path $vddDir -Filter "*settings*.xml" -Recurse -File -ErrorAction SilentlyContinue | Select-Object -First 1
    if ($xml) {
        New-Item -ItemType Directory -Path "C:\VirtualDisplayDriver" -Force | Out-Null
        Copy-Item -LiteralPath $xml.FullName -Destination "C:\VirtualDisplayDriver\vdd_settings.xml" -Force
    }

    $hwid = "Root\MttVDD"
    $m = Select-String -Path $inf.FullName -Pattern "(Root\\[A-Za-z0-9_]+)" | Select-Object -First 1
    if ($m -and $m.Matches.Count -gt 0) {
        $hwid = $m.Matches[0].Groups[1].Value
    }

    # Skip device creation if Virtual Display Driver is already active
    $existing = Get-CimInstance Win32_VideoController -ErrorAction SilentlyContinue |
        Where-Object { $_.Name -match "Virtual Display|MttVDD|IddSample" }
    if (-not $existing) {
        & $nefcon.FullName --create-device-node --class-name Display --class-guid "4D36E968-E325-11CE-BFC1-08002BE10318" --hardware-id $hwid
        if ($LASTEXITCODE -ne 0) {
            throw "nefconc --create-device-node failed with exit code $LASTEXITCODE"
        }
        & $nefcon.FullName --install-driver --inf-path $inf.FullName
        if ($LASTEXITCODE -ne 0) {
            throw "nefconc --install-driver failed with exit code $LASTEXITCODE"
        }
        Start-Sleep -Seconds 3
    }

    Write-Host "==> Active Windows Desktop Displays:"
    pwsh -NoProfile -Command '
Add-Type -AssemblyName System.Windows.Forms
foreach ($s in [System.Windows.Forms.Screen]::AllScreens) {
    Write-Host "    $($s.DeviceName) Primary=$($s.Primary) Bounds=$($s.Bounds) WorkArea=$($s.WorkingArea)"
}
'
}

# 3. Cached ffmpeg.exe (gyan.dev essentials) + Python Pillow
if ($EnableRecording) {
    $ffmpegDir = Join-Path $CacheDir "ffmpeg"
    $ffmpegExe = Join-Path $ffmpegDir "ffmpeg.exe"
    if (-not (Test-Path -LiteralPath $ffmpegExe)) {
        New-Item -ItemType Directory -Path $ffmpegDir -Force | Out-Null
        $ffArchive = Join-Path $CacheDir "ffmpeg-release-essentials.7z"
        $ffUrl = "https://www.gyan.dev/ffmpeg/builds/ffmpeg-release-essentials.7z"
        Write-Host "==> Downloading ffmpeg essentials (.7z) into cache..."
        try {
            Invoke-DownloadWithRetry -Url $ffUrl -OutFile $ffArchive
            $sevenZip = Get-Command 7z -ErrorAction Stop
            & $sevenZip.Source e $ffArchive "-o$ffmpegDir" "ffmpeg.exe" -r -y | Out-Null
            Remove-Item -LiteralPath $ffArchive -Force -ErrorAction SilentlyContinue
        } catch {
            Write-Warning "Failed to provision ffmpeg.exe: $_"
        }
    }
    if (Test-Path -LiteralPath $ffmpegExe) {
        $env:LIVE_DESKTOP_FFMPEG = $ffmpegExe
        $env:PATH = "$ffmpegDir;$env:PATH"
        if ($env:GITHUB_ENV) {
            Add-Content -Path $env:GITHUB_ENV -Value "LIVE_DESKTOP_FFMPEG=$ffmpegExe"
        }
        if ($env:GITHUB_PATH) {
            Add-Content -Path $env:GITHUB_PATH -Value $ffmpegDir
        }
        Write-Host "==> Ready ffmpeg: $ffmpegExe"
    }

    python -c "import PIL" 2>$null
    if ($LASTEXITCODE -ne 0) {
        Write-Host "==> Installing Pillow wheel..."
        python -m pip install --quiet --only-binary=:all: pillow
    }
}

# 4. Cached TightVNC Server (application mode) + noVNC static frontend
if ($EnableWebVnc) {
    $tvnCacheDir = Join-Path $CacheDir "tightvnc-$TightVncVersion"
    $tvnMsi = Join-Path $tvnCacheDir "tightvnc-$TightVncVersion-gpl-setup-64bit.msi"
    $tvnExe = "C:\Program Files\TightVNC\tvnserver.exe"
    if (-not (Test-Path -LiteralPath $tvnExe)) {
        if (-not (Test-Path -LiteralPath $tvnMsi)) {
            New-Item -ItemType Directory -Path $tvnCacheDir -Force | Out-Null
            $tvnUrl = "https://www.tightvnc.com/download/$TightVncVersion/tightvnc-$TightVncVersion-gpl-setup-64bit.msi"
            Write-Host "==> Downloading TightVNC $TightVncVersion MSI..."
            try {
                Invoke-DownloadWithRetry -Url $tvnUrl -OutFile $tvnMsi
            } catch {
                Write-Warning "Failed to download TightVNC MSI: $_"
            }
        }
        if (Test-Path -LiteralPath $tvnMsi) {
            Write-Host "==> Silently installing TightVNC Server (application mode)..."
            $msiProc = Start-Process -FilePath "msiexec.exe" -ArgumentList @(
                "/i", "`"$tvnMsi`"",
                "/quiet", "/norestart",
                'ADDLOCAL="Server"',
                "SERVER_REGISTER_AS_SERVICE=0",
                "SERVER_ADD_FIREWALL_EXCEPTION=0"
            ) -Wait -PassThru
            if ($msiProc.ExitCode -ne 0) {
                Write-Warning "TightVNC MSI install exited with code $($msiProc.ExitCode)"
            }
        }
    }
    if (Test-Path -LiteralPath $tvnExe) {
        $env:LIVE_DESKTOP_TVNSERVER = $tvnExe
        if ($env:GITHUB_ENV) {
            Add-Content -Path $env:GITHUB_ENV -Value "LIVE_DESKTOP_TVNSERVER=$tvnExe"
        }
        Write-Host "==> Ready TightVNC Server: $tvnExe"
    }

    $novncDir = Join-Path $CacheDir "novnc"
    $novncHtml = Join-Path $novncDir "vnc.html"
    if (-not (Test-Path -LiteralPath $novncHtml)) {
        $novncZip = Join-Path $CacheDir "novnc-$NoVncVersion.zip"
        $novncExtract = Join-Path $CacheDir "novnc-extract"
        $novncUrl = "https://github.com/novnc/noVNC/archive/refs/tags/v$NoVncVersion.zip"
        Write-Host "==> Downloading noVNC v$NoVncVersion static frontend..."
        try {
            Invoke-DownloadWithRetry -Url $novncUrl -OutFile $novncZip
            if (Test-Path -LiteralPath $novncExtract) { Remove-Item -LiteralPath $novncExtract -Recurse -Force }
            Expand-Archive -Path $novncZip -DestinationPath $novncExtract -Force
            Remove-Item -LiteralPath $novncZip -Force -ErrorAction SilentlyContinue
            $inner = Get-ChildItem -Path $novncExtract -Directory | Select-Object -First 1
            if ($inner) {
                if (Test-Path -LiteralPath $novncDir) { Remove-Item -LiteralPath $novncDir -Recurse -Force }
                Move-Item -LiteralPath $inner.FullName -Destination $novncDir
            }
            if (Test-Path -LiteralPath $novncExtract) { Remove-Item -LiteralPath $novncExtract -Recurse -Force }
        } catch {
            Write-Warning "Failed to provision noVNC static frontend: $_"
        }
    }
    if (Test-Path -LiteralPath $novncHtml) {
        $env:LIVE_DESKTOP_NOVNC_DIR = $novncDir
        if ($env:GITHUB_ENV) {
            Add-Content -Path $env:GITHUB_ENV -Value "LIVE_DESKTOP_NOVNC_DIR=$novncDir"
        }
        Write-Host "==> Ready noVNC static frontend: $novncDir"
    }
}
