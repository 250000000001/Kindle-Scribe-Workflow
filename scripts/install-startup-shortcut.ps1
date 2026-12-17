<#
Creates a per-user Startup shortcut so start-kindle-scribe-tool.bat runs hidden at Windows login.
No elevation needed. Remove with -Uninstall.
#>
param([switch]$Uninstall)
$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $PSScriptRoot
$bat = Join-Path $root 'start-kindle-scribe-tool.bat'
$startup = Join-Path $env:APPDATA 'Microsoft\Windows\Start Menu\Programs\Startup'
$link = Join-Path $startup 'Kindle Scribe MCP.lnk'
if ($Uninstall) { Remove-Item -LiteralPath $link -ErrorAction SilentlyContinue; "Removed $link"; return }
if (-not (Test-Path -LiteralPath $bat)) { throw "Missing $bat" }
if (-not (Test-Path -LiteralPath $startup)) { throw "Startup folder not found: $startup" }
$shell = New-Object -ComObject WScript.Shell
$sc = $shell.CreateShortcut($link)
$sc.TargetPath = (Get-Command powershell.exe).Source
# Hidden PowerShell launches the batch loop in a hidden window: no popup at login.
$sc.Arguments = "-NoProfile -WindowStyle Hidden -Command `"Start-Process -FilePath '$bat' -WorkingDirectory '$root' -WindowStyle Hidden`""
$sc.WorkingDirectory = $root
$sc.WindowStyle = 7
$sc.Description = 'Kindle Scribe MCP bridge (port 8111)'
$sc.Save()
"Installed $link"
