#Requires -Version 7.0
[CmdletBinding()]
param(
    [ValidateSet('x64', 'arm64')]
    [string]$Arch,
    [string]$FirmwareBuildDir = 'firmware/build',
    [string]$FirmwareReleaseDir = '',
    [switch]$SkipAndroidApk,
    [string]$PrebuiltApk = '',
    [switch]$SkipAgentBuild,
    [string]$PrebuiltAgentJs = '',
    [string]$PythonExe = ''
)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'
$PSNativeCommandUseErrorActionPreference = $false
$ProgressPreference = 'SilentlyContinue'

$RepoRoot = (Resolve-Path (Join-Path $PSScriptRoot '..\..')).Path

function Resolve-TargetArch {
    param([string]$RequestedArch)
    if ($RequestedArch) {
        return $RequestedArch
    }
    $osArch = [System.Runtime.InteropServices.RuntimeInformation]::OSArchitecture
    if ($osArch -eq [System.Runtime.InteropServices.Architecture]::Arm64) {
        return 'arm64'
    }
    if ($osArch -eq [System.Runtime.InteropServices.Architecture]::X64) {
        return 'x64'
    }
    $procArch = [System.Runtime.InteropServices.RuntimeInformation]::ProcessArchitecture
    if ($procArch -eq [System.Runtime.InteropServices.Architecture]::Arm64) {
        return 'arm64'
    }
    if ($procArch -eq [System.Runtime.InteropServices.Architecture]::X64) {
        return 'x64'
    }
    throw "不支持的 Windows 架构: OS=$osArch, Process=$procArch"
}

function Resolve-RepoPath {
    param([Parameter(Mandatory = $true)][string]$PathValue)
    if ([System.IO.Path]::IsPathRooted($PathValue)) {
        return $PathValue
    }
    return (Join-Path $RepoRoot $PathValue)
}

function Invoke-Native {
    param(
        [Parameter(Mandatory = $true)][string]$FilePath,
        [Parameter(Mandatory = $true)][string[]]$ArgumentList
    )
    & $FilePath @ArgumentList
    if ($LASTEXITCODE -ne 0) {
        throw "命令执行失败 (退出码 $LASTEXITCODE): $FilePath $($ArgumentList -join ' ')"
    }
}

function Invoke-DownloadWithRetry {
    param(
        [Parameter(Mandatory = $true)][string]$Uri,
        [Parameter(Mandatory = $true)][string]$OutFile,
        [int]$MaxAttempts = 3
    )
    $parent = Split-Path -Parent $OutFile
    if ($parent) {
        New-Item -ItemType Directory -Force -Path $parent | Out-Null
    }
    $tmpFile = "$OutFile.download.tmp"
    for ($attempt = 1; $attempt -le $MaxAttempts; $attempt++) {
        try {
            Remove-Item -Force -ErrorAction SilentlyContinue $tmpFile
            Invoke-WebRequest -Uri $Uri -OutFile $tmpFile -TimeoutSec 180
            Move-Item -Force $tmpFile $OutFile
            return
        }
        catch {
            Remove-Item -Force -ErrorAction SilentlyContinue $tmpFile
            if ($attempt -ge $MaxAttempts) {
                throw "下载失败 ($Uri): $($_.Exception.Message)"
            }
            Start-Sleep -Seconds (2 * $attempt)
        }
    }
}

function Assert-Sha256Match {
    param(
        [Parameter(Mandatory = $true)][string]$FilePath,
        [Parameter(Mandatory = $true)][string]$ExpectedSha256,
        [Parameter(Mandatory = $true)][string]$Label
    )
    $actual = (Get-FileHash -Path $FilePath -Algorithm SHA256).Hash.ToLowerInvariant()
    $expected = $ExpectedSha256.Trim().ToLowerInvariant()
    if ($actual -ne $expected) {
        throw "$Label SHA-256 校验失败: 期望 $expected，实际 $actual"
    }
}

function Assert-ElfXzMachine {
    param(
        [Parameter(Mandatory = $true)][string]$Python,
        [Parameter(Mandatory = $true)][string]$XzPath,
        [Parameter(Mandatory = $true)][int]$ExpectedMachine
    )
    $code = @'
import lzma, sys
path, expected = sys.argv[1], int(sys.argv[2])
with lzma.open(path, 'rb') as stream:
    header = stream.read(20)
if len(header) < 20 or header[:4] != b'\x7fELF':
    raise SystemExit(f'Invalid ELF header in {path}')
machine = int.from_bytes(header[18:20], 'little')
if machine != expected:
    raise SystemExit(f'ELF e_machine mismatch in {path}: {machine} != {expected}')
'@
    & $Python -c $code $XzPath $ExpectedMachine
    if ($LASTEXITCODE -ne 0) {
        throw "frida-server ELF 头校验失败: $XzPath (期望 e_machine=$ExpectedMachine)"
    }
}

function Resolve-PythonExecutable {
    param(
        [string]$RequestedPython,
        [Parameter(Mandatory = $true)][string]$TargetArch
    )
    $resolved = $null
    if ($RequestedPython) {
        $resolved = Resolve-RepoPath $RequestedPython
        if (-not (Test-Path -LiteralPath $resolved -PathType Leaf)) {
            throw "指定的 Python 不存在: $resolved"
        }
    }
    else {
        $venvPython = Join-Path $RepoRoot '.venv\Scripts\python.exe'
        if (Test-Path -LiteralPath $venvPython -PathType Leaf) {
            $resolved = $venvPython
        }
        else {
            $cmd = Get-Command python -ErrorAction SilentlyContinue
            if ($cmd) {
                $resolved = $cmd.Source
            }
        }
    }
    if (-not $resolved) {
        throw '未找到 Python，请先激活虚拟环境或安装 Python 3.12'
    }

    $expectedMachine = if ($TargetArch -eq 'arm64') { 'ARM64' } else { 'AMD64' }
    $actualMachine = (& $resolved -c "import platform; print(platform.machine().upper())").Trim()
    if ($LASTEXITCODE -ne 0) {
        throw "无法查询 Python 架构: $resolved"
    }
    if ($actualMachine -ne $expectedMachine) {
        throw "Python 架构与目标打包架构不一致: Python=$actualMachine，目标=$expectedMachine ($TargetArch)"
    }

    foreach ($mod in @('PyInstaller', 'serial', 'frida', 'esptool')) {
        & $resolved -c "import $mod" 2>$null
        if ($LASTEXITCODE -ne 0) {
            throw "Python 缺少依赖模块 '$mod'，请运行: `"$resolved`" -m pip install -r mac/manager/requirements.txt"
        }
    }
    return $resolved
}

function Resolve-IsccExecutable {
    $candidates = @()
    if ($env:INNO_SETUP_ISCC) {
        $candidates += $env:INNO_SETUP_ISCC
    }
    $inPath = Get-Command ISCC.exe -ErrorAction SilentlyContinue
    if ($inPath) {
        $candidates += $inPath.Source
    }
    if (${env:ProgramFiles(x86)}) {
        $candidates += (Join-Path ${env:ProgramFiles(x86)} 'Inno Setup 6\ISCC.exe')
        $candidates += (Join-Path ${env:ProgramFiles(x86)} 'Inno Setup 7\ISCC.exe')
    }
    if ($env:ProgramFiles) {
        $candidates += (Join-Path $env:ProgramFiles 'Inno Setup 6\ISCC.exe')
        $candidates += (Join-Path $env:ProgramFiles 'Inno Setup 7\ISCC.exe')
    }
    if ($env:LOCALAPPDATA) {
        $candidates += (Join-Path $env:LOCALAPPDATA 'Programs\Inno Setup 6\ISCC.exe')
        $candidates += (Join-Path $env:LOCALAPPDATA 'Programs\Inno Setup 7\ISCC.exe')
    }
    foreach ($candidate in $candidates) {
        if ($candidate -and (Test-Path -LiteralPath $candidate -PathType Leaf)) {
            return $candidate
        }
    }
    throw '未找到 Inno Setup 6 (ISCC.exe)。请安装 Inno Setup 6（例如 choco install innosetup -y 或从 jrsoftware.org 安装）。'
}

function Invoke-WindowsSign {
    param(
        [Parameter(Mandatory = $true)][string]$FilePath,
        [Parameter(Mandatory = $true)][string]$WorkDir
    )
    $template = $env:WINDOWS_SIGN_CMD
    if ([string]::IsNullOrWhiteSpace($template)) {
        return
    }
    $quoted = '"' + $FilePath + '"'
    $cmdLine = if ($template.Contains('{file}')) {
        $template.Replace('{file}', $quoted)
    }
    else {
        "$template $quoted"
    }
    $signCmdFile = Join-Path $WorkDir 'sign-step.cmd'
    $scriptText = "@echo off`r`n$cmdLine`r`nexit /b %ERRORLEVEL%`r`n"
    [System.IO.File]::WriteAllText($signCmdFile, $scriptText, [System.Text.Encoding]::UTF8)
    try {
        & cmd.exe /d /c $signCmdFile
        if ($LASTEXITCODE -ne 0) {
            throw "代码签名命令失败 (退出码 $LASTEXITCODE): $FilePath"
        }
    }
    finally {
        Remove-Item -Force -ErrorAction SilentlyContinue $signCmdFile
    }
}

$Arch = Resolve-TargetArch -RequestedArch $Arch
$Python = Resolve-PythonExecutable -RequestedPython $PythonExe -TargetArch $Arch

Push-Location $RepoRoot
try {
    $releaseJsonPath = Join-Path $RepoRoot 'mac\packaging\release.json'
    if (-not (Test-Path -LiteralPath $releaseJsonPath -PathType Leaf)) {
        throw "缺少版本描述文件: $releaseJsonPath"
    }
    $release = Get-Content -Raw -Encoding UTF8 -Path $releaseJsonPath | ConvertFrom-Json
    $version = [string]$release.version
    if ([string]::IsNullOrWhiteSpace($version)) {
        throw 'mac/packaging/release.json 中缺少 version 字段'
    }

    $buildDir = Join-Path $RepoRoot "dist\windows-build\$Arch"
    $cacheDir = Join-Path $RepoRoot 'dist\windows-cache'
    $stageDir = Join-Path $RepoRoot "dist\windows-stage\$Arch"
    $outDir = Join-Path $RepoRoot 'dist\windows'

    if (Test-Path -LiteralPath $stageDir) {
        Remove-Item -Recurse -Force -Path $stageDir
    }
    $stageAppDir = Join-Path $stageDir 'app'
    $stageRuntimeDir = Join-Path $stageDir 'runtime'
    $stageResourcesDir = Join-Path $stageDir 'resources'

    New-Item -ItemType Directory -Force -Path $buildDir, $cacheDir, $outDir, $stageAppDir, $stageRuntimeDir, $stageResourcesDir | Out-Null

    Write-Host "==> 构建 BLEWright Windows $version ($Arch)"

    # 1. Android Frida agent.js
    $agentJsPath = Join-Path $RepoRoot 'dist\android\agent.js'
    if ($PrebuiltAgentJs) {
        $resolvedAgent = Resolve-RepoPath $PrebuiltAgentJs
        if (-not (Test-Path -LiteralPath $resolvedAgent -PathType Leaf)) {
            throw "找不到预构建 agent.js: $resolvedAgent"
        }
        $agentJsPath = $resolvedAgent
    }
    elseif ($SkipAgentBuild) {
        if (-not (Test-Path -LiteralPath $agentJsPath -PathType Leaf)) {
            throw "指定了 -SkipAgentBuild 但缺少 $agentJsPath"
        }
    }
    else {
        $npmCmd = (Get-Command npm -ErrorAction Stop).Source
        if (-not (Test-Path -LiteralPath (Join-Path $RepoRoot 'node_modules'))) {
            Invoke-Native -FilePath $npmCmd -ArgumentList @('ci')
        }
        Invoke-Native -FilePath $npmCmd -ArgumentList @('run', 'build:android')
        if (-not (Test-Path -LiteralPath $agentJsPath -PathType Leaf)) {
            throw "npm run build:android 未产出 $agentJsPath"
        }
    }

    # 2. Android Explorer APK
    $apkPath = Join-Path $RepoRoot 'dist\android\explorer\blewright-explorer.apk'
    if ($PrebuiltApk) {
        $resolvedApk = Resolve-RepoPath $PrebuiltApk
        if (-not (Test-Path -LiteralPath $resolvedApk -PathType Leaf)) {
            throw "找不到预构建 APK: $resolvedApk"
        }
        $apkPath = $resolvedApk
    }
    elseif ($SkipAndroidApk) {
        if (-not (Test-Path -LiteralPath $apkPath -PathType Leaf)) {
            throw "指定了 -SkipAndroidApk 但缺少 $apkPath"
        }
    }
    else {
        Invoke-Native -FilePath $Python -ArgumentList @((Join-Path $RepoRoot 'android\explorer\build.py'))
        if (-not (Test-Path -LiteralPath $apkPath -PathType Leaf)) {
            throw "android/explorer/build.py 未产出 $apkPath"
        }
    }

    # 3. 生成 Windows 应用图标并发布 .NET 8 WPF 桌面端（自包含）
    $iconScript = Join-Path $RepoRoot 'windows\tools\make_icon.py'
    if (-not (Test-Path -LiteralPath $iconScript -PathType Leaf)) {
        throw "缺少图标生成脚本: $iconScript"
    }
    $buildIconPath = Join-Path $buildDir 'AppIcon.ico'
    Invoke-Native -FilePath $Python -ArgumentList @($iconScript, $buildIconPath)
    if (-not (Test-Path -LiteralPath $buildIconPath -PathType Leaf)) {
        throw "图标生成失败: $buildIconPath"
    }
    Copy-Item -Force -Path $buildIconPath -Destination (Join-Path $stageAppDir 'AppIcon.ico')

    $desktopCsproj = Join-Path $RepoRoot 'windows\desktop\BLEWright.Desktop\BLEWright.Desktop.csproj'
    if (-not (Test-Path -LiteralPath $desktopCsproj -PathType Leaf)) {
        throw "缺少 WPF 工程文件: $desktopCsproj"
    }
    $dotnetCmd = (Get-Command dotnet -ErrorAction Stop).Source
    Invoke-Native -FilePath $dotnetCmd -ArgumentList @(
        'publish', $desktopCsproj,
        '-c', 'Release',
        '-r', "win-$Arch",
        '--self-contained', 'true',
        '-p:PublishSingleFile=false',
        "-p:ApplicationIcon=$buildIconPath",
        '-o', $stageAppDir
    )
    $desktopExe = Join-Path $stageAppDir 'BLEWright.exe'
    if (-not (Test-Path -LiteralPath $desktopExe -PathType Leaf)) {
        throw "dotnet publish 未生成 $desktopExe"
    }
    if (-not (Test-Path -LiteralPath (Join-Path $stageAppDir 'coreclr.dll') -PathType Leaf)) {
        throw "dotnet publish 产物缺少 coreclr.dll，未能确认 --self-contained true 生效"
    }

    # 4. 冻结 BLEWrightRuntime（严格隔离 GPLv2 esptool）
    $frozenDist = Join-Path $buildDir 'frozen'
    $frozenRuntimeDir = Join-Path $frozenDist 'BLEWrightRuntime'
    if (Test-Path -LiteralPath $frozenRuntimeDir) {
        Remove-Item -Recurse -Force -Path $frozenRuntimeDir
    }
    $pyInstallerArgs = @(
        '-m', 'PyInstaller',
        '--noconfirm', '--clean', '--onedir',
        '--name', 'BLEWrightRuntime',
        '--distpath', $frozenDist,
        '--workpath', (Join-Path $buildDir 'pyinstaller'),
        '--specpath', $buildDir,
        '--paths', (Join-Path $RepoRoot 'mac\manager'),
        '--paths', (Join-Path $RepoRoot 'firmware\tools'),
        '--hidden-import', 'serial',
        '--hidden-import', 'serial.tools.list_ports',
        '--hidden-import', 'serial_client',
        '--exclude-module', 'esptool',
        '--exclude-module', 'espefuse',
        '--exclude-module', 'espsecure',
        '--exclude-module', 'esp_rfc2217_server',
        '--collect-all', 'frida'
    )
    if (Test-Path -LiteralPath (Join-Path $RepoRoot 'mac\manager\win_supervisor.py') -PathType Leaf) {
        $pyInstallerArgs += @('--hidden-import', 'win_supervisor')
    }
    $pyInstallerArgs += (Join-Path $RepoRoot 'mac\manager\entry.py')
    Invoke-Native -FilePath $Python -ArgumentList $pyInstallerArgs

    $esptoolLeak = @(Get-ChildItem -Path $frozenRuntimeDir -Recurse -Force -Filter '*esptool*')
    if ($esptoolLeak.Count -gt 0) {
        $paths = ($esptoolLeak | ForEach-Object { $_.FullName }) -join ', '
        throw "BLEWrightRuntime 冻结产物中不得包含 GPLv2 组件 esptool: $paths"
    }
    $fridaPyd = @(Get-ChildItem -Path $frozenRuntimeDir -Recurse -File -Filter '_frida*.pyd')
    if ($fridaPyd.Count -eq 0) {
        throw "BLEWrightRuntime 冻结产物中缺少 _frida*.pyd"
    }
    Copy-Item -Recurse -Force -Path (Join-Path $frozenRuntimeDir '*') -Destination $stageRuntimeDir
    $stagedRuntimeExe = Join-Path $stageRuntimeDir 'BLEWrightRuntime.exe'
    if (-not (Test-Path -LiteralPath $stagedRuntimeExe -PathType Leaf)) {
        throw "缺少冻结运行时: $stagedRuntimeExe"
    }
    Invoke-Native -FilePath $stagedRuntimeExe -ArgumentList @('--check-idle')

    # 5. 独立冻结 esptool.exe 并导出 GPLv2 许可证
    $esptoolEntry = Join-Path $buildDir 'esptool_entry.py'
    [System.IO.File]::WriteAllText($esptoolEntry, "import esptool`nesptool._main()`n", [System.Text.UTF8Encoding]::new($false))
    $frozenEsptoolDir = Join-Path $frozenDist 'esptool'
    if (Test-Path -LiteralPath $frozenEsptoolDir) {
        Remove-Item -Recurse -Force -Path $frozenEsptoolDir
    }
    Invoke-Native -FilePath $Python -ArgumentList @(
        '-m', 'PyInstaller',
        '--noconfirm', '--clean', '--onedir',
        '--name', 'esptool',
        '--distpath', $frozenDist,
        '--workpath', (Join-Path $buildDir 'pyinstaller-esptool'),
        '--specpath', $buildDir,
        '--collect-all', 'esptool',
        $esptoolEntry
    )
    $stageEsptoolDir = Join-Path $stageRuntimeDir 'esptool-cli'
    New-Item -ItemType Directory -Force -Path $stageEsptoolDir | Out-Null
    Copy-Item -Recurse -Force -Path (Join-Path $frozenEsptoolDir '*') -Destination $stageEsptoolDir
    $stagedEsptoolExe = Join-Path $stageEsptoolDir 'esptool.exe'
    if (-not (Test-Path -LiteralPath $stagedEsptoolExe -PathType Leaf)) {
        throw "缺少独立冻结的 esptool.exe: $stagedEsptoolExe"
    }
    Invoke-Native -FilePath $stagedEsptoolExe -ArgumentList @('version')

    $esptoolLicenseOut = Join-Path $stageRuntimeDir 'ESPTOOL-LICENSE.txt'
    $licenseScript = @'
import importlib.metadata, pathlib, sys
dist = importlib.metadata.distribution('esptool')
files = [
    f for f in (dist.files or [])
    if '.dist-info/' in f.as_posix() and any(k in f.name.lower() for k in ('license', 'copying'))
]
if not files:
    raise SystemExit('Missing license file in esptool dist-info')
files.sort(key=lambda f: (len(f.parts), f.as_posix()))
text = dist.locate_file(files[0]).read_text(encoding='utf-8')
if 'GNU GENERAL PUBLIC LICENSE' not in text:
    raise SystemExit('Unexpected esptool license content')
pathlib.Path(sys.argv[1]).write_text(text, encoding='utf-8')
'@
    Invoke-Native -FilePath $Python -ArgumentList @('-c', $licenseScript, $esptoolLicenseOut)

    # 6. 下载并校验官方 Node.js (v22.14.0 LTS 默认)
    $rawNodeVer = if ([string]::IsNullOrWhiteSpace($env:BLEWRIGHT_NODE_VERSION)) { 'v22.14.0' } else { $env:BLEWRIGHT_NODE_VERSION.Trim() }
    $nodeVersion = 'v' + $rawNodeVer.TrimStart('v', 'V')
    $nodeArchive = "node-$nodeVersion-win-$Arch.zip"
    $nodeArchivePath = Join-Path $cacheDir $nodeArchive
    $nodeShasumsPath = Join-Path $cacheDir "node-$nodeVersion-SHASUMS256.txt"

    Invoke-DownloadWithRetry -Uri "https://nodejs.org/dist/$nodeVersion/SHASUMS256.txt" -OutFile $nodeShasumsPath
    $shaLine = Get-Content -Path $nodeShasumsPath -Encoding UTF8 |
        Where-Object { $_ -match ("^([0-9a-fA-F]{64})\s+\*?" + [regex]::Escape($nodeArchive) + "$") } |
        Select-Object -First 1
    if (-not $shaLine) {
        throw "在 $nodeVersion SHASUMS256.txt 中未找到 $nodeArchive"
    }
    $expectedNodeSha = ($shaLine -split '\s+')[0].ToLowerInvariant()

    if (Test-Path -LiteralPath $nodeArchivePath -PathType Leaf) {
        $cachedSha = (Get-FileHash -Path $nodeArchivePath -Algorithm SHA256).Hash.ToLowerInvariant()
        if ($cachedSha -ne $expectedNodeSha) {
            Remove-Item -Force $nodeArchivePath
        }
    }
    if (-not (Test-Path -LiteralPath $nodeArchivePath -PathType Leaf)) {
        Invoke-DownloadWithRetry -Uri "https://nodejs.org/dist/$nodeVersion/$nodeArchive" -OutFile $nodeArchivePath
    }
    Assert-Sha256Match -FilePath $nodeArchivePath -ExpectedSha256 $expectedNodeSha -Label $nodeArchive

    $nodeExtractDir = Join-Path $buildDir 'node-extract'
    if (Test-Path -LiteralPath $nodeExtractDir) {
        Remove-Item -Recurse -Force -Path $nodeExtractDir
    }
    Expand-Archive -Path $nodeArchivePath -DestinationPath $nodeExtractDir -Force
    $nodeInnerDir = Join-Path $nodeExtractDir "node-$nodeVersion-win-$Arch"
    $nodeExeSource = Join-Path $nodeInnerDir 'node.exe'
    $nodeLicSource = Join-Path $nodeInnerDir 'LICENSE'
    if (-not (Test-Path -LiteralPath $nodeExeSource -PathType Leaf) -or -not (Test-Path -LiteralPath $nodeLicSource -PathType Leaf)) {
        throw "Node.js 压缩包结构异常: $nodeInnerDir"
    }
    Copy-Item -Force -Path $nodeExeSource -Destination (Join-Path $stageRuntimeDir 'node.exe')
    Copy-Item -Force -Path $nodeLicSource -Destination (Join-Path $stageRuntimeDir 'NODE-LICENSE')
    Invoke-Native -FilePath (Join-Path $stageRuntimeDir 'node.exe') -ArgumentList @('--version')

    # 7. 组装 resources 目录
    $resProtocolDir = Join-Path $stageResourcesDir 'protocol'
    New-Item -ItemType Directory -Force -Path $resProtocolDir | Out-Null
    Copy-Item -Recurse -Force -Path (Join-Path $RepoRoot 'protocol\*') -Destination $resProtocolDir

    $resMacPkgDir = Join-Path $stageResourcesDir 'mac\packaging'
    New-Item -ItemType Directory -Force -Path $resMacPkgDir | Out-Null
    Copy-Item -Force -Path $releaseJsonPath -Destination (Join-Path $resMacPkgDir 'release.json')
    Copy-Item -Recurse -Force -Path (Join-Path $RepoRoot 'mac\service') -Destination (Join-Path $stageResourcesDir 'mac\service')
    Copy-Item -Recurse -Force -Path (Join-Path $RepoRoot 'mac\backends') -Destination (Join-Path $stageResourcesDir 'mac\backends')

    $resFwToolsDir = Join-Path $stageResourcesDir 'firmware\tools'
    $resFwReleaseDir = Join-Path $stageResourcesDir 'firmware\release'
    New-Item -ItemType Directory -Force -Path $resFwToolsDir, $resFwReleaseDir | Out-Null
    Copy-Item -Force -Path (Join-Path $RepoRoot 'firmware\tools\serial_client.py') -Destination (Join-Path $resFwToolsDir 'serial_client.py')

    if ($FirmwareReleaseDir) {
        $resolvedFwRelease = Resolve-RepoPath $FirmwareReleaseDir
        $manifestPath = Join-Path $resolvedFwRelease 'manifest.json'
        if (-not (Test-Path -LiteralPath $manifestPath -PathType Leaf)) {
            throw "预编译固件目录缺少 manifest.json: $resolvedFwRelease"
        }
        $fwVerifyScript = @'
import hashlib, json, pathlib, shutil, sys
src = pathlib.Path(sys.argv[1]).resolve()
dst = pathlib.Path(sys.argv[2]).resolve()
manifest = json.loads((src / 'manifest.json').read_text(encoding='utf-8'))
files = manifest.get('files')
if not isinstance(files, list) or not files:
    raise SystemExit('manifest.json files list is empty')
for entry in files:
    rel = entry['file']
    src_file = (src / rel).resolve()
    if src_file.parent != src or not src_file.is_file():
        raise SystemExit(f'Invalid firmware file path: {rel}')
    digest = hashlib.sha256(src_file.read_bytes()).hexdigest()
    if digest != entry['sha256']:
        raise SystemExit(f'Firmware SHA-256 mismatch for {rel}: {digest} != {entry["sha256"]}')
    shutil.copy2(src_file, dst / src_file.name)
shutil.copy2(src / 'manifest.json', dst / 'manifest.json')
'@
        Invoke-Native -FilePath $Python -ArgumentList @('-c', $fwVerifyScript, $resolvedFwRelease, $resFwReleaseDir)
    }
    else {
        $resolvedFwBuild = Resolve-RepoPath $FirmwareBuildDir
        $flasherArgsPath = Join-Path $resolvedFwBuild 'flasher_args.json'
        if (-not (Test-Path -LiteralPath $flasherArgsPath -PathType Leaf)) {
            throw "固件构建目录缺少 flasher_args.json: $resolvedFwBuild（可改用 -FirmwareReleaseDir 传入预编译目录）"
        }
        $fwGenScript = @'
import hashlib, json, pathlib, shutil, sys
source = pathlib.Path(sys.argv[1]).resolve()
out = pathlib.Path(sys.argv[2]).resolve()
flasher = json.loads((source / 'flasher_args.json').read_text(encoding='utf-8'))
files = []
for offset, name in flasher['flash_files'].items():
    src = (source / name).resolve()
    if not src.is_file():
        raise SystemExit(f'Missing firmware binary: {src}')
    dest = out / src.name
    shutil.copy2(src, dest)
    files.append(dict(offset=offset, file=dest.name, sha256=hashlib.sha256(dest.read_bytes()).hexdigest()))
(out / 'manifest.json').write_text(json.dumps(dict(chip='esp32s3', files=files), indent=2), encoding='utf-8')
'@
        Invoke-Native -FilePath $Python -ArgumentList @('-c', $fwGenScript, $resolvedFwBuild, $resFwReleaseDir)
    }

    $resLauncherDir = Join-Path $stageResourcesDir 'android\launcher'
    $resExplorerDir = Join-Path $stageResourcesDir 'android\explorer'
    $resToolsDir = Join-Path $stageResourcesDir 'android\tools'
    $resDistAndroidDir = Join-Path $stageResourcesDir 'dist\android'
    $resDistExplorerDir = Join-Path $stageResourcesDir 'dist\android\explorer'
    New-Item -ItemType Directory -Force -Path $resLauncherDir, $resExplorerDir, $resToolsDir, $resDistAndroidDir, $resDistExplorerDir | Out-Null

    Copy-Item -Force -Path (Join-Path $RepoRoot 'android\launcher\*.py') -Destination $resLauncherDir
    Copy-Item -Force -Path (Join-Path $RepoRoot 'android\explorer\run_workstation.py') -Destination (Join-Path $resExplorerDir 'run_workstation.py')
    Copy-Item -Force -Path $agentJsPath -Destination (Join-Path $resDistAndroidDir 'agent.js')
    Copy-Item -Force -Path $apkPath -Destination (Join-Path $resDistExplorerDir 'blewright-explorer.apk')

    # Android platform-tools (adb.exe + AdbWinApi.dll + AdbWinUsbApi.dll + ADB-NOTICE.txt)
    $platformToolsDir = $null
    $sdkCandidates = @()
    if ($env:ANDROID_SDK_ROOT) { $sdkCandidates += (Join-Path $env:ANDROID_SDK_ROOT 'platform-tools') }
    if ($env:ANDROID_HOME) { $sdkCandidates += (Join-Path $env:ANDROID_HOME 'platform-tools') }
    if ($env:LOCALAPPDATA) { $sdkCandidates += (Join-Path $env:LOCALAPPDATA 'Android\Sdk\platform-tools') }
    foreach ($candidate in $sdkCandidates) {
        if ($candidate -and
            (Test-Path -LiteralPath (Join-Path $candidate 'adb.exe') -PathType Leaf) -and
            (Test-Path -LiteralPath (Join-Path $candidate 'AdbWinApi.dll') -PathType Leaf) -and
            (Test-Path -LiteralPath (Join-Path $candidate 'AdbWinUsbApi.dll') -PathType Leaf) -and
            (Test-Path -LiteralPath (Join-Path $candidate 'NOTICE.txt') -PathType Leaf)) {
            $platformToolsDir = $candidate
            break
        }
    }
    if (-not $platformToolsDir) {
        $ptZip = Join-Path $cacheDir 'platform-tools-latest-windows.zip'
        if (-not (Test-Path -LiteralPath $ptZip -PathType Leaf)) {
            Invoke-DownloadWithRetry -Uri 'https://dl.google.com/android/repository/platform-tools-latest-windows.zip' -OutFile $ptZip
        }
        $ptExtract = Join-Path $buildDir 'platform-tools-extract'
        if (Test-Path -LiteralPath $ptExtract) {
            Remove-Item -Recurse -Force -Path $ptExtract
        }
        Expand-Archive -Path $ptZip -DestinationPath $ptExtract -Force
        $platformToolsDir = Join-Path $ptExtract 'platform-tools'
    }
    Copy-Item -Force -Path (Join-Path $platformToolsDir 'adb.exe') -Destination (Join-Path $resToolsDir 'adb.exe')
    Copy-Item -Force -Path (Join-Path $platformToolsDir 'AdbWinApi.dll') -Destination (Join-Path $resToolsDir 'AdbWinApi.dll')
    Copy-Item -Force -Path (Join-Path $platformToolsDir 'AdbWinUsbApi.dll') -Destination (Join-Path $resToolsDir 'AdbWinUsbApi.dll')
    Copy-Item -Force -Path (Join-Path $platformToolsDir 'NOTICE.txt') -Destination (Join-Path $resToolsDir 'ADB-NOTICE.txt')

    # Frida Server 17.5.1 (x86_64 + arm64)
    $fridaSpecs = @(
        @{ Arch = 'x86_64'; Machine = 62; Url = 'https://github.com/frida/frida/releases/download/17.5.1/frida-server-17.5.1-android-x86_64.xz' },
        @{ Arch = 'arm64';  Machine = 183; Url = 'https://github.com/frida/frida/releases/download/17.5.1/frida-server-17.5.1-android-arm64.xz' }
    )
    foreach ($spec in $fridaSpecs) {
        $fileName = "frida-server-$($spec.Arch).xz"
        $distFrida = Join-Path $RepoRoot "dist\$fileName"
        if (-not (Test-Path -LiteralPath $distFrida -PathType Leaf)) {
            Invoke-DownloadWithRetry -Uri $spec.Url -OutFile $distFrida
        }
        Assert-ElfXzMachine -Python $Python -XzPath $distFrida -ExpectedMachine $spec.Machine
        Copy-Item -Force -Path $distFrida -Destination (Join-Path $resToolsDir $fileName)
    }

    # 清除 *.md 与 __pycache__ / *.pyc
    Get-ChildItem -Path $stageResourcesDir -Recurse -Force -Include '*.md', '*.pyc' -File | Remove-Item -Force
    Get-ChildItem -Path $stageResourcesDir -Recurse -Force -Directory -Filter '__pycache__' | Remove-Item -Recurse -Force

    # 校验暂存目录完整契约
    $requiredStageFiles = @(
        'app\BLEWright.exe',
        'app\AppIcon.ico',
        'runtime\BLEWrightRuntime.exe',
        'runtime\node.exe',
        'runtime\NODE-LICENSE',
        'runtime\esptool-cli\esptool.exe',
        'runtime\ESPTOOL-LICENSE.txt',
        'resources\protocol\constants.json',
        'resources\protocol\workstation-contract.json',
        'resources\mac\packaging\release.json',
        'resources\mac\service\main.js',
        'resources\firmware\tools\serial_client.py',
        'resources\firmware\release\manifest.json',
        'resources\android\launcher\auto_connect.py',
        'resources\android\launcher\run.py',
        'resources\android\explorer\run_workstation.py',
        'resources\android\tools\adb.exe',
        'resources\android\tools\AdbWinApi.dll',
        'resources\android\tools\AdbWinUsbApi.dll',
        'resources\android\tools\ADB-NOTICE.txt',
        'resources\android\tools\frida-server-x86_64.xz',
        'resources\android\tools\frida-server-arm64.xz',
        'resources\dist\android\agent.js',
        'resources\dist\android\explorer\blewright-explorer.apk'
    )
    foreach ($rel in $requiredStageFiles) {
        $full = Join-Path $stageDir $rel
        if (-not (Test-Path -LiteralPath $full -PathType Leaf)) {
            throw "暂存目录缺少必需文件: $full"
        }
    }

    # 8. 可选代码签名与 Inno Setup 打包
    if (-not [string]::IsNullOrWhiteSpace($env:WINDOWS_SIGN_CMD)) {
        $stageExes = @(Get-ChildItem -Path $stageDir -Recurse -File -Filter '*.exe')
        foreach ($exe in $stageExes) {
            Invoke-WindowsSign -FilePath $exe.FullName -WorkDir $buildDir
        }
    }

    $isccPath = Resolve-IsccExecutable
    $issPath = Join-Path $PSScriptRoot 'blewright.iss'
    $installerBase = "BLEWright-$version-win-$Arch-setup"
    $installerPath = Join-Path $outDir "$installerBase.exe"
    if (Test-Path -LiteralPath $installerPath) {
        Remove-Item -Force -Path $installerPath
    }

    Invoke-Native -FilePath $isccPath -ArgumentList @(
        "/DMyAppVersion=$version",
        "/DMyArch=$Arch",
        "/DStageDir=$($stageDir.TrimEnd('\', '/'))",
        "/DOutputDir=$($outDir.TrimEnd('\', '/'))",
        "/DOutputBaseFilename=$installerBase",
        $issPath
    )

    if (-not (Test-Path -LiteralPath $installerPath -PathType Leaf)) {
        throw "ISCC 未生成安装包: $installerPath"
    }

    if (-not [string]::IsNullOrWhiteSpace($env:WINDOWS_SIGN_CMD)) {
        Invoke-WindowsSign -FilePath $installerPath -WorkDir $buildDir
    }

    $installerHash = (Get-FileHash -Path $installerPath -Algorithm SHA256).Hash.ToLowerInvariant()
    $shaFilePath = Join-Path $outDir "SHA256SUMS-$Arch.txt"
    $shaLineOut = "$installerHash  $installerBase.exe`n"
    [System.IO.File]::WriteAllText($shaFilePath, $shaLineOut, [System.Text.UTF8Encoding]::new($false))

    Write-Host "==> 打包完成: $installerPath"
    Write-Host "==> SHA-256: $shaFilePath ($installerHash)"
}
finally {
    Pop-Location
}
