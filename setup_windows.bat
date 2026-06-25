@echo off
setlocal

if not exist config.yaml (
  copy config.example.yaml config.yaml >nul
  echo Created config.yaml from config.example.yaml
)

if not exist .env (
  copy .env.example .env >nul
  echo Created .env from .env.example
)

python -m pip install -r requirements.txt
python -m playwright install chromium

echo.
echo Setup complete.
echo Edit config.yaml, then run run_dashboard.bat
pause
