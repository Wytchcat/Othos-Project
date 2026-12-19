@echo off
rem Starts Opera with the AI-only profile (never the user's everyday one) and a debug port open on this computer only.
rem Run it only when you want the AI browser; close that Opera window to close the port.
set "OPERA=%LOCALAPPDATA%\Programs\Opera\opera.exe"
set "PROFILE=%USERPROFILE%\opera-ai\profile"
start "" "%OPERA%" --user-data-dir="%PROFILE%" --remote-debugging-port=9222 --remote-debugging-address=127.0.0.1 --no-first-run --no-default-browser-check
