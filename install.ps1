# Deploy HeadsetSwitcher for ALL users on this PC.
# Must be run as Administrator (writes to Program Files + the all-users Startup folder).
#
#   powershell -ExecutionPolicy Bypass -File install.ps1
#
# What it does:
#   1. Copies dist\HeadsetSwitcher.exe to C:\Program Files\HeadsetSwitcher\
#   2. Creates a shortcut in the all-users Startup folder so the tray app
#      launches automatically in every user's session at logon.

$ErrorActionPreference = "Stop"

# --- admin check ---
$isAdmin = ([Security.Principal.WindowsPrincipal] `
    [Security.Principal.WindowsIdentity]::GetCurrent()
    ).IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
if (-not $isAdmin) {
    Write-Error "Please run this script as Administrator."
    exit 1
}

$exeSource = Join-Path $PSScriptRoot "dist\HeadsetSwitcher.exe"
if (-not (Test-Path $exeSource)) {
    Write-Error "dist\HeadsetSwitcher.exe not found. Run build.ps1 first."
    exit 1
}

# --- stop any running instance so the exe isn't locked (for re-installs) ---
Get-Process HeadsetSwitcher -ErrorAction SilentlyContinue | Stop-Process -Force -ErrorAction SilentlyContinue
Start-Sleep -Milliseconds 500

# --- 1. copy exe to Program Files ---
$installDir = Join-Path $env:ProgramFiles "HeadsetSwitcher"
New-Item -ItemType Directory -Force -Path $installDir | Out-Null
$exeDest = Join-Path $installDir "HeadsetSwitcher.exe"
Copy-Item $exeSource $exeDest -Force
Write-Host "Installed to $exeDest"

# --- 2. shortcut in the all-users Startup folder ---
$startup = [Environment]::GetFolderPath("CommonStartup")
$shortcutPath = Join-Path $startup "HeadsetSwitcher.lnk"
$shell = New-Object -ComObject WScript.Shell
$shortcut = $shell.CreateShortcut($shortcutPath)
$shortcut.TargetPath = $exeDest
$shortcut.WorkingDirectory = $installDir
$shortcut.Description = "G522 headset audio switcher"
$shortcut.Save()
Write-Host "Created startup shortcut for all users: $shortcutPath"

# --- launch it now for the current user too ---
Start-Process $exeDest
Write-Host ""
Write-Host "Installed. It will start automatically for every user at logon,"
Write-Host "and has been launched now for the current session."
Write-Host ""
Write-Host "To uninstall: delete '$shortcutPath' and '$installDir'."
