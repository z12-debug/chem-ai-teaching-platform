@echo off
chcp 65001 >nul
cd /d %~dp0
echo 正在启动 ChemAI 架构升级版（FastAPI + SQLAlchemy）...
python -m uvicorn main:app --host 0.0.0.0 --port 8100
pause
