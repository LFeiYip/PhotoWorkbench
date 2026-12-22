@echo off
chcp 65001 >nul
cd /d "%~dp0"
echo 正在启动 PhotoWorkbench 统一照片工作台（http://127.0.0.1:8780）...
python app.py --port 8780
pause
