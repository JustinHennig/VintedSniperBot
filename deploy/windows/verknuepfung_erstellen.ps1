# Creates the "Vinted Zentrale" shortcut on the desktop and in the start menu.
# Run once in the bot folder:  powershell -ExecutionPolicy Bypass -File deploy\windows\verknuepfung_erstellen.ps1
# Then right-click the desktop icon > "An Taskleiste anheften" (Windows doesn't allow pinning by script).

$root = (Resolve-Path "$PSScriptRoot\..\..").Path
$pythonw = Join-Path $root ".venv\Scripts\pythonw.exe"
if (-not (Test-Path $pythonw)) { $pythonw = (Get-Command pythonw.exe -ErrorAction SilentlyContinue).Source }
if (-not $pythonw) { Write-Error "pythonw.exe nicht gefunden. Erst die .venv anlegen (siehe README)."; exit 1 }

$shell = New-Object -ComObject WScript.Shell
foreach ($dir in @([Environment]::GetFolderPath("Desktop"), (Join-Path $env:APPDATA "Microsoft\Windows\Start Menu\Programs"))) {
    $lnk = $shell.CreateShortcut((Join-Path $dir "Vinted Zentrale.lnk"))
    $lnk.TargetPath = $pythonw
    $lnk.Arguments = "`"$root\app_start.pyw`""
    $lnk.WorkingDirectory = $root
    $lnk.IconLocation = "$root\frontend\app.ico"
    $lnk.Description = "Vinted Bot + Listing-Zentrale"
    $lnk.Save()
    Write-Host "Verknuepfung erstellt: $dir\Vinted Zentrale.lnk"
}
Write-Host "Fertig. Desktop-Symbol 'Vinted Zentrale' rechts anklicken > An Taskleiste anheften."
