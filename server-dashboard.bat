@echo off
rem Opens the SERVER's dashboard at http://localhost:8051 through a private SSH tunnel.
rem Keep this window open while you use the dashboard; close it to disconnect.
start "" http://localhost:8051
ssh -i "%USERPROFILE%\.ssh\YOUR_KEY.pem" -N -L 8051:localhost:8050 -o ServerAliveInterval=30 ubuntu@YOUR_SERVER_IP
