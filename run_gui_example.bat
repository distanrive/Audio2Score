@echo off
REM ============================================================
REM Audio2Score Godot GUI launcher
REM
REM The backend does NOT need to be started manually: Godot will
REM auto-start the Python backend (audio2score conda env) from the
REM [backend] section in godot_gui/project.godot when it cannot connect.
REM
REM Open the Godot editor instead:  run_godot_gui.bat -e
REM ============================================================

set "GODOT="
set "PROJECT=%~dp0godot_gui"

if not exist "%GODOT%" (
    echo [ERROR] Godot not found: %GODOT%
    echo         Edit the GODOT variable in this script to point to your Godot 4.7 exe.
    pause
    exit /b 1
)
if not exist "%PROJECT%\project.godot" (
    echo [ERROR] Project not found: %PROJECT%\project.godot
    pause
    exit /b 1
)

start "" "%GODOT%" --path "%PROJECT%" %*
exit /b 0
