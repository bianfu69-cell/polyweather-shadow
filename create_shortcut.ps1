$ErrorActionPreference = "Stop"

$ProjectRoot = Split-Path -Parent $MyInvocation.MyCommand.Path
$PythonExe = Join-Path $ProjectRoot ".venv\Scripts\python.exe"
$PythonwExe = Join-Path $ProjectRoot ".venv\Scripts\pythonw.exe"
$LaunchScript = Join-Path $ProjectRoot "launch.pyw"
$IconPath = Join-Path $ProjectRoot "data\polyweather.ico"

if (-not (Test-Path $PythonExe)) {
    throw "Virtual environment python not found: $PythonExe"
}
if (-not (Test-Path $PythonwExe)) {
    throw "Virtual environment pythonw not found: $PythonwExe"
}

$DataDir = Join-Path $ProjectRoot "data"
if (-not (Test-Path $DataDir)) {
    New-Item -ItemType Directory -Path $DataDir | Out-Null
}

$PrevPythonPath = $env:PYTHONPATH
$PrevQtPlatform = $env:QT_QPA_PLATFORM

try {
    # Generate app icon
    $env:PYTHONPATH = $ProjectRoot
    $env:QT_QPA_PLATFORM = "offscreen"
    & $PythonExe -c "from PySide6.QtGui import QGuiApplication; app = QGuiApplication([]); from polyweather.config import ICON_PATH; from polyweather.ui.theme import save_app_ico; save_app_ico(ICON_PATH); print('Saved icon:', ICON_PATH)"
    if ($LASTEXITCODE -ne 0) {
        throw "Failed to generate polyweather.ico (exit code $LASTEXITCODE)"
    }
} finally {
    if ($null -eq $PrevPythonPath) {
        Remove-Item Env:PYTHONPATH -ErrorAction SilentlyContinue
    } else {
        $env:PYTHONPATH = $PrevPythonPath
    }
    if ($null -eq $PrevQtPlatform) {
        Remove-Item Env:QT_QPA_PLATFORM -ErrorAction SilentlyContinue
    } else {
        $env:QT_QPA_PLATFORM = $PrevQtPlatform
    }
}

$Desktop = [Environment]::GetFolderPath("Desktop")
$ShortcutPath = Join-Path $Desktop "PolyWeather 量化终端.lnk"

$WshShell = New-Object -ComObject WScript.Shell
$Shortcut = $WshShell.CreateShortcut($ShortcutPath)
$Shortcut.TargetPath = $PythonwExe
$Shortcut.Arguments = "`"$LaunchScript`""
$Shortcut.WorkingDirectory = $ProjectRoot
$Shortcut.IconLocation = "$IconPath,0"
$Shortcut.Description = "PolyWeather 量化终端 — Polymarket 天气实盘级桌面客户端"
$Shortcut.Save()

if (Test-Path $ShortcutPath) {
    Write-Output "Created Desktop Shortcut: $ShortcutPath"
    Write-Output "Verified shortcut exists: True"
} else {
    throw "Shortcut creation failed: $ShortcutPath not found"
}
