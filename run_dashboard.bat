@echo off
python -m uvicorn app.dashboard.server:app --host 127.0.0.1 --port 8000
pause
