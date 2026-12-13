# Run once in the bot folder:  powershell -ExecutionPolicy Bypass -File deploy\windows\verknuepfung_erstellen.ps1
# Then right-click the desktop icon > "An Taskleiste anheften" (Windows does not allow pinning by script).
# Creates the "Vinted Zentrale" shortcut (desktop + start menu). The icon is copied
# under a new name every time, so Windows can't show an old cached icon.
$root = (Resolve-Path "$PSScriptRoot\..\..").Path
$pythonw = Join-Path $root ".venv\Scripts\pythonw.exe"
if (-not (Test-Path $pythonw)) { $pythonw = (Get-Command pythonw.exe -ErrorAction SilentlyContinue).Source }
if (-not $pythonw) { Write-Error "pythonw.exe nicht gefunden."; exit 1 }

$iconDir = Join-Path $root "data\app_icon"
New-Item -ItemType Directory -Force -Path $iconDir | Out-Null
Get-ChildItem $iconDir -Filter *.ico -ErrorAction SilentlyContinue | Remove-Item -ErrorAction SilentlyContinue
$hash = (Get-FileHash (Join-Path $root "frontend\app.ico") -Algorithm MD5).Hash.Substring(0,8)
$icon = Join-Path $iconDir ("vinted_zentrale_" + $hash + ".ico")
Copy-Item (Join-Path $root "frontend\app.ico") $icon -Force

$shell = New-Object -ComObject WScript.Shell
foreach ($dir in @([Environment]::GetFolderPath("Desktop"), (Join-Path $env:APPDATA "Microsoft\Windows\Start Menu\Programs"))) {
    $path = Join-Path $dir "Vinted Zentrale.lnk"
    Remove-Item $path -ErrorAction SilentlyContinue
    $lnk = $shell.CreateShortcut($path)
    $lnk.TargetPath = $pythonw
    $lnk.Arguments = "`"$root\app_start.pyw`""
    $lnk.WorkingDirectory = $root
    $lnk.IconLocation = "$icon,0"
    $lnk.Description = "Vinted Bot + Listing-Zentrale"
    $lnk.Save()
    Write-Host "Verknuepfung erstellt: $path"
}
Write-Host "Symbol: $icon"
