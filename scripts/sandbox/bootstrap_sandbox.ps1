$ErrorActionPreference = 'Stop'

$Installers = 'C:\collect_fire_data\sandbox\installers'
$Requirements = 'C:\collect_fire\requirements.txt'
$PythonTarget = 'C:\Python312'
$PythonExe = Join-Path $PythonTarget 'python.exe'

function Get-Python312 {
    $candidates = @(
        $PythonExe,
        (Join-Path $env:LOCALAPPDATA 'Programs\Python\Python312\python.exe')
    )
    foreach ($candidate in $candidates) {
        if (Test-Path -LiteralPath $candidate -PathType Leaf) {
            $version = (& $candidate --version 2>&1 | Out-String).Trim()
            if ($LASTEXITCODE -eq 0 -and $version -match '^Python 3\.12\.') {
                return $candidate
            }
        }
    }
    return $null
}

try {
    if (-not (Test-Path -LiteralPath $Requirements -PathType Leaf)) {
        throw "Repository requirements file is missing: $Requirements"
    }
    if (-not (Test-Path -LiteralPath $Installers -PathType Container)) {
        New-Item -ItemType Directory -Path $Installers -Force | Out-Null
    }

    $python = Get-Python312
    if (-not $python) {
        $pythonInstaller = Get-ChildItem -LiteralPath $Installers -File |
            Where-Object { $_.Name -match '(?i)^python[-_]?3\.12.*\.exe$' } |
            Sort-Object LastWriteTime -Descending |
            Select-Object -First 1
        if (-not $pythonInstaller) {
            throw "Python 3.12 is not installed and no Python 3.12 installer was found in $Installers"
        }

        Write-Host "Installing Python 3.12 silently from $($pythonInstaller.Name) ..."
        $install = Start-Process -FilePath $pythonInstaller.FullName -ArgumentList @(
            '/quiet', 'InstallAllUsers=1', "TargetDir=$PythonTarget",
            'PrependPath=1', 'Include_launcher=1', 'Include_test=0'
        ) -Wait -PassThru
        if ($install.ExitCode -ne 0) {
            throw "Python 3.12 installer failed with exit code $($install.ExitCode)"
        }
        $python = Get-Python312
        if (-not $python) {
            throw 'Python installer completed but Python 3.12 could not be located.'
        }
    }

    Write-Host "Using $python"
    & $python -m ensurepip --upgrade
    if ($LASTEXITCODE -ne 0) {
        throw "ensurepip failed with exit code $LASTEXITCODE"
    }

    $wheelFiles = @(Get-ChildItem -LiteralPath $Installers -Recurse -File -Filter '*.whl')
    if ($wheelFiles.Count -gt 0) {
        $wheelDirectories = @($wheelFiles | ForEach-Object { $_.DirectoryName } | Sort-Object -Unique)
        $pipArgs = @('-m', 'pip', 'install', '--no-index')
        foreach ($directory in $wheelDirectories) {
            $pipArgs += @('--find-links', $directory)
        }
        $pipArgs += @('-r', $Requirements)
        Write-Host "Installing dependencies from the offline wheel cache ($($wheelFiles.Count) wheels) ..."
        & $python @pipArgs
        $offlineExitCode = $LASTEXITCODE
    }
    else {
        $offlineExitCode = 1
        Write-Warning "No .whl files found in $Installers; using online pip installation."
    }

    if ($offlineExitCode -ne 0) {
        Write-Warning 'Offline dependency installation was unavailable or incomplete; falling back to online pip.'
        & $python -m pip install -r $Requirements
        if ($LASTEXITCODE -ne 0) {
            throw "Online dependency installation failed with exit code $LASTEXITCODE"
        }
    }

    $wechatInstaller = Get-ChildItem -LiteralPath $Installers -File |
        Where-Object { $_.Name -match '(?i)(wechat|weixin).*\.(exe|msi)$' } |
        Sort-Object LastWriteTime -Descending |
        Select-Object -First 1

    if ($wechatInstaller) {
        Write-Host "Installing WeChat silently from $($wechatInstaller.Name) ..."
        if ($wechatInstaller.Extension -ieq '.msi') {
            $install = Start-Process -FilePath 'msiexec.exe' -ArgumentList @(
                '/i', "`"$($wechatInstaller.FullName)`"", '/qn', '/norestart'
            ) -Wait -PassThru
        }
        else {
            # WeChat's Windows installer supports the common NSIS /S silent switch.
            $install = Start-Process -FilePath $wechatInstaller.FullName -ArgumentList '/S' -Wait -PassThru
        }
        if ($install.ExitCode -ne 0) {
            throw "WeChat silent installer failed with exit code $($install.ExitCode); no interactive installer was launched."
        }
    }

    $programFilesX86 = [Environment]::GetFolderPath('ProgramFilesX86')
    $wechatCandidates = @(
        # WeChat 4.x uses the Weixin product name and executable.
        (Join-Path $env:ProgramFiles 'Tencent\Weixin\Weixin.exe'),
        (Join-Path $programFilesX86 'Tencent\Weixin\Weixin.exe'),
        (Join-Path $env:LOCALAPPDATA 'Programs\Tencent\Weixin\Weixin.exe'),
        (Join-Path $env:APPDATA 'Tencent\Weixin\Weixin.exe'),
        # Retain compatibility with installations using the older WeChat.exe name.
        (Join-Path $env:ProgramFiles 'Tencent\WeChat\WeChat.exe'),
        (Join-Path $programFilesX86 'Tencent\WeChat\WeChat.exe'),
        (Join-Path $env:LOCALAPPDATA 'Programs\Tencent\WeChat\WeChat.exe'),
        (Join-Path $env:APPDATA 'Tencent\WeChat\WeChat.exe')
    )
    $wechatExe = $wechatCandidates | Where-Object { Test-Path -LiteralPath $_ -PathType Leaf } | Select-Object -First 1
    if ($wechatExe) {
        Start-Process -FilePath $wechatExe
        Write-Host "Started WeChat: $wechatExe"
    }
    elseif ($wechatInstaller) {
        Write-Warning 'WeChat installer completed, but WeChat.exe was not found in the standard install locations.'
    }
    else {
        Write-Host 'No WeChat installer was provided; install WeChat separately before collection.'
    }

    Add-Type -AssemblyName System.Windows.Forms
    $message = @'
环境就绪，请扫码登录微信并打开一次内置浏览器，然后双击运行 run_in_sandbox.ps1。

请保持内置浏览器窗口可见但被其他窗口遮挡，不要最小化。
'@
    [System.Windows.Forms.MessageBox]::Show(
        $message,
        'collect_fire Windows Sandbox',
        [System.Windows.Forms.MessageBoxButtons]::OK,
        [System.Windows.Forms.MessageBoxIcon]::Information,
        [System.Windows.Forms.MessageBoxDefaultButton]::Button1,
        [System.Windows.Forms.MessageBoxOptions]::DefaultDesktopOnly
    ) | Out-Null
}
catch {
    Write-Warning ("Bootstrap failed: " + $_.Exception.Message)
    try {
        Add-Type -AssemblyName System.Windows.Forms -ErrorAction Stop
        [System.Windows.Forms.MessageBox]::Show(
            "沙盒环境引导失败：`n$($_.Exception.Message)",
            'collect_fire Windows Sandbox - 错误',
            [System.Windows.Forms.MessageBoxButtons]::OK,
            [System.Windows.Forms.MessageBoxIcon]::Error
        ) | Out-Null
    }
    catch {
        Write-Warning 'Could not display the desktop error dialog; see the PowerShell error above.'
    }
    exit 1
}
