@echo off
cd /d "%~dp0"
if exist data\bot.pid (
    powershell -NoProfile -Command "$p = Get-Process -Id (Get-Content data\bot.pid) -ErrorAction SilentlyContinue; if ($p -and $p.ProcessName -eq 'pythonw') { exit 1 } else { exit 0 }"
    if errorlevel 1 (
        echo Bot is already running. Run stop-bot.bat first.
        exit /b 1
    )
    del data\bot.pid
)
powershell -NoProfile -Command "$p = Start-Process -FilePath '.venv\Scripts\pythonw.exe' -ArgumentList 'run_all.py' -WorkingDirectory '%~dp0' -PassThru; $p.Id | Out-File -Encoding ascii data\bot.pid"
echo Started. Check progress with:  .venv\Scripts\python report.py
