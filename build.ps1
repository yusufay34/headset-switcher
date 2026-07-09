# Build HeadsetSwitcher.exe as a standalone, windowed (no console) single file.
# Run from the project root:  powershell -ExecutionPolicy Bypass -File build.ps1

$ErrorActionPreference = "Stop"

# Ensure PyInstaller is available in the uv environment.
uv run python -m PyInstaller --version *> $null
if ($LASTEXITCODE -ne 0) {
    Write-Host "Installing pyinstaller into the project environment..."
    uv add --dev pyinstaller
}

Write-Host "Building HeadsetSwitcher.exe..."
uv run python -m PyInstaller `
    --noconfirm `
    --clean `
    --onefile `
    --windowed `
    --name HeadsetSwitcher `
    --collect-all hid `
    --collect-submodules pystray `
    --collect-submodules comtypes `
    --collect-submodules pycaw `
    tray_app.py

if ($LASTEXITCODE -ne 0) {
    Write-Error "Build failed."
    exit 1
}

Write-Host ""
Write-Host "Done. Executable is at: dist\HeadsetSwitcher.exe"
Write-Host "Next: run install.ps1 as Administrator to deploy for all users."
