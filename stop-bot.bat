@echo off
cd /d "%~dp0"
if not exist data\bot.pid (
    echo No running bot found.
    exit /b 0
)
rem Only kill the PID if it is still our bot (after a reboot Windows may reuse the number)
powershell -NoProfile -Command "$id = Get-Content data\bot.pid; $p = Get-Process -Id $id -ErrorAction SilentlyContinue; if ($p -and $p.ProcessName -eq 'pythonw') { Stop-Process -Id $id -Force; 'Stopped.' } else { 'Bot was not running.' }"
del data\bot.pid
