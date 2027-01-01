# Creates a shortcut in your Startup folder so the worker starts when you sign in to Windows.
$startup = [Environment]::GetFolderPath("Startup")
$shell = New-Object -ComObject WScript.Shell
$lnk = $shell.CreateShortcut((Join-Path $startup "Social Automation.lnk"))
$lnk.TargetPath = "D:\Claude\Claude Code Skills\tools\social-automation\venv\Scripts\pythonw.exe"
$lnk.Arguments = "-m socialauto serve --no-browser"
$lnk.WorkingDirectory = $PSScriptRoot
$lnk.Save()
Write-Output "Startup shortcut created in $startup"
