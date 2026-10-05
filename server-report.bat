@echo off
rem Prints the paper-trading report from the SERVER.
ssh -i "%USERPROFILE%\.ssh\YOUR_KEY.pem" ubuntu@YOUR_SERVER_IP "cd ~/arb-paper-bot && .venv/bin/python report.py %*"
pause
