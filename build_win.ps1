# Package app.py (ListenStudio) into a Windows program folder with PyInstaller.
#
# Needs: Python 3.10+ from python.org (it includes Tk).
# Usage (PowerShell):  .\build_win.ps1
#   or pick the Python:  .\build_win.ps1 -Python C:\path\to\python.exe
# Output: dist\ListenStudio\ListenStudio.exe and dist\ListenStudio-win-x64.zip
#
# Note: like the Mac build, Whisper (torch is 1GB+) is NOT put in the package.
#   For transcription and subtitles the program looks for a Python on the computer that
#   has Whisper (pip install faster-whisper), or the one named in the JINGTING_PYTHON
#   environment variable (see intensive_listening.find_external_python).
param([string]$Python = "python")
$ErrorActionPreference = "Stop"
Set-Location $PSScriptRoot

# A clean venv, so nothing extra (torch, whisper, ...) from another environment gets bundled.
# --clear empties it every time: if it was made by another Python version, packages left in it
# have binaries (.pyd) for that version and the .exe fails with "No module named '_cffi_backend'".
& $Python -m venv --clear .venv-build
if ($LASTEXITCODE -ne 0) { throw "venv failed" }
$py = ".venv-build\Scripts\python.exe"
& $py -m pip install -q --upgrade pip
& $py -m pip install -q -r requirements.txt pyinstaller
if ($LASTEXITCODE -ne 0) { throw "pip install failed" }

& $py -c "import tkinter; tkinter.Tk().destroy()"
if ($LASTEXITCODE -ne 0) { throw "这个 Python 没有可用的 Tk，请装 python.org 的 Python" }

# --onedir (the default) starts much faster than --onefile, which unpacks everything on each start.
# --collect-all: bundle binaries such as the tkdnd drag-and-drop library, PortAudio, the ffmpeg
# libraries, and espeak-ng / onnxruntime for reading aloud; certifi's certificates make the
# HTTPS connection for Edge online voices work.
& $py -m PyInstaller --noconfirm --clean --windowed `
    --name ListenStudio `
    --collect-all tkinterdnd2 `
    --collect-all sounddevice `
    --collect-all av `
    --collect-all espeakng_loader `
    --collect-all kokoro_onnx `
    --collect-all onnxruntime `
    --collect-data certifi `
    app.py
if ($LASTEXITCODE -ne 0) { throw "PyInstaller failed" }

$zip = "dist\ListenStudio-win-x64.zip"
if (Test-Path $zip) { Remove-Item $zip }
Compress-Archive -Path dist\ListenStudio -DestinationPath $zip
Write-Host "完成：dist\ListenStudio\ListenStudio.exe  和  $zip"
