@echo off
REM ===================================================================
REM  Double-click this to start the Prediction Market Arb Bot.
REM  It just runs start.py with your installed Python and keeps the
REM  window open if anything goes wrong.
REM ===================================================================
cd /d "%~dp0"

REM Prefer the Windows "py" launcher; fall back to "python" if absent.
where py >nul 2>nul
if %errorlevel%==0 (
    py start.py
) else (
    python start.py
)

if %errorlevel% neq 0 (
    echo.
    echo The bot exited with an error. See the messages above.
    pause
)
