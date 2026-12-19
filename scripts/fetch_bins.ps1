# 下载 AI插帧工具 的第三方依赖到 bin/（FFmpeg + RIFE），不提交进仓库。
#
# 用法：
#   pwsh scripts/fetch_bins.ps1              # 下载到仓库根目录的 bin/
#   pwsh scripts/fetch_bins.ps1 -Force       # 强制重新下载
#   pwsh scripts/fetch_bins.ps1 -Dest D:\x   # 指定输出目录
#
# 说明：从官方地址下载固定版本，逐个文件做 SHA256 校验，不一致直接失败。

param(
    [string]$Dest = (Join-Path (Split-Path -Parent $PSScriptRoot) 'bin'),
    [switch]$Force
)

$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'

# 使用 Gyan 在 GitHub 上的官方镜像：与 gyan.dev 的 9.0.2 essentials 包内容相同，但更稳定、更快
$ffUrl   = 'https://github.com/GyanD/codexffmpeg/releases/download/9.0.2/ffmpeg-9.0.2-essentials_build.zip'
$rifeUrl = 'https://github.com/nihui/rife-ncnn-vulkan/releases/download/20221029/rife-ncnn-vulkan-20221029-windows.zip'

function Get-RemoteFile {
    param([string]$Url, [string]$OutFile)
    $curl = Get-Command curl.exe -ErrorAction SilentlyContinue
    if ($curl) {
        & $curl.Source -L --fail --silent --show-error --retry 3 --retry-delay 2 -o $OutFile $Url
        if ($LASTEXITCODE -ne 0) { throw "下载失败: $Url" }
    } else {
        # Windows PowerShell 5.1 默认不启用 TLS 1.2，显式打开
        try { [Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12 } catch {}
        Write-Host ("下载: " + $Url)
        Invoke-WebRequest -Uri $Url -OutFile $OutFile -UseBasicParsing
    }
}

# v1.4.0 / v1.5.0 构建时使用的文件 SHA256（2026-12）
$expected = @{
    'ffmpeg.exe'           = '3256173F3F8BFFD7DF12227C68ADF68025EDB1832273A9530688A7BB1ED8EDEC'
    'ffprobe.exe'          = 'F0D36ECBBDD3BCFAC3EFA078C96C7271C2E68B3810595552AC3B7F17E9A65C52'
    'rife-ncnn-vulkan.exe' = '4B970319DB2814C82B15FCEED8193151560A676A9EB63F20D4877BE77B98F44F'
    'vcomp140.dll'         = '54FE6B087528B33C2969143D811EB62F1BD49071D37DE9DB0745FC079764D698'
    'flownet.bin'          = 'F334ED2260149CE0188A6DCF049844E8B0CDD912E01CBCFB63553157D2508958'
    'flownet.param'        = '28DF14D57A225725EE5386F52EBA422488450D37C9F40800ED4F62E8BA846692'
}

$files = @(
    'ffmpeg.exe',
    'ffprobe.exe',
    'rife-ncnn-vulkan.exe',
    'vcomp140.dll',
    'rife-v4.6\flownet.bin',
    'rife-v4.6\flownet.param'
)

if (-not $Force) {
    $missing = @($files | Where-Object { -not (Test-Path -LiteralPath (Join-Path $Dest $_)) })
    if ($missing.Count -eq 0) {
        Write-Host 'bin/ 依赖已齐全；如需重新下载请加 -Force'
        exit 0
    }
    Write-Host ("缺少: " + ($missing -join ', '))
}

$tmp = Join-Path $env:TEMP ('aivideointerp_bins_' + [guid]::NewGuid().ToString('N'))
New-Item -ItemType Directory -Path $tmp -Force | Out-Null
try {
    Write-Host '[1/3] 下载 FFmpeg 9.0.2 essentials（压缩包 ~115 MB）...'
    $ffZip = Join-Path $tmp 'ffmpeg.zip'
    Get-RemoteFile -Url $ffUrl -OutFile $ffZip
    Expand-Archive -Path $ffZip -DestinationPath (Join-Path $tmp 'ffmpeg') -Force

    Write-Host '[2/3] 下载 RIFE (rife-ncnn-vulkan 20221029)（压缩包 ~431 MB，仅保留 rife-v4.6）...'
    $rifeZip = Join-Path $tmp 'rife.zip'
    Get-RemoteFile -Url $rifeUrl -OutFile $rifeZip
    Expand-Archive -Path $rifeZip -DestinationPath (Join-Path $tmp 'rife') -Force

    Write-Host "[3/3] 复制到 $Dest ..."
    New-Item -ItemType Directory -Path $Dest -Force | Out-Null
    $ff      = Get-ChildItem (Join-Path $tmp 'ffmpeg') -Recurse -Filter 'ffmpeg.exe' | Select-Object -First 1
    $ffprobe = Get-ChildItem (Join-Path $tmp 'ffmpeg') -Recurse -Filter 'ffprobe.exe' | Select-Object -First 1
    $rifeExe = Get-ChildItem (Join-Path $tmp 'rife') -Recurse -Filter 'rife-ncnn-vulkan.exe' | Select-Object -First 1
    $vcomp   = Get-ChildItem (Join-Path $tmp 'rife') -Recurse -Filter 'vcomp140.dll' | Select-Object -First 1
    $model   = Get-ChildItem (Join-Path $tmp 'rife') -Recurse -Directory -Filter 'rife-v4.6' | Select-Object -First 1

    if (-not ($ff -and $ffprobe -and $rifeExe -and $vcomp -and $model)) {
        throw '下载包里没有找到预期文件（ffmpeg.exe / ffprobe.exe / rife-ncnn-vulkan.exe / vcomp140.dll / rife-v4.6）'
    }

    Copy-Item -LiteralPath $ff.FullName      -Destination (Join-Path $Dest 'ffmpeg.exe')           -Force
    Copy-Item -LiteralPath $ffprobe.FullName -Destination (Join-Path $Dest 'ffprobe.exe')          -Force
    Copy-Item -LiteralPath $rifeExe.FullName -Destination (Join-Path $Dest 'rife-ncnn-vulkan.exe') -Force
    Copy-Item -LiteralPath $vcomp.FullName   -Destination (Join-Path $Dest 'vcomp140.dll')         -Force
    $modelDest = Join-Path $Dest 'rife-v4.6'
    New-Item -ItemType Directory -Path $modelDest -Force | Out-Null
    Copy-Item -Path (Join-Path $model.FullName '*') -Destination $modelDest -Force
}
finally {
    Remove-Item -LiteralPath $tmp -Recurse -Force -ErrorAction SilentlyContinue
}

# ---- 校验 ----
$bad = @()
foreach ($rel in $files) {
    $full = Join-Path $Dest $rel
    if (-not (Test-Path -LiteralPath $full)) {
        Write-Warning "缺失 $rel"
        $bad += $rel
        continue
    }
    $hash = (Get-FileHash -LiteralPath $full -Algorithm SHA256).Hash
    $name = Split-Path $rel -Leaf
    if ($expected.ContainsKey($name)) {
        if ($hash -eq $expected[$name]) {
            Write-Host ("OK   {0,-24} {1}" -f $rel, $hash)
        }
        else {
            Write-Warning ("HASH MISMATCH {0}: got {1}, expected {2}" -f $rel, $hash, $expected[$name])
            $bad += $rel
        }
    }
}

if ($bad.Count -gt 0) {
    Write-Error ("以下文件缺失或哈希不一致: " + ($bad -join ', '))
    exit 1
}
Write-Host '依赖就绪。'
