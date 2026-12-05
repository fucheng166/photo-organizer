@echo off
chcp 65001 >nul
cd /d %~dp0
echo [1/3] 检查 Python...
python --version || (echo 未找到 Python，请先安装 Python 3.10+ 并勾选 Add python.exe to PATH & pause & exit /b 1)
echo [2/3] 安装依赖...
python -m pip install -r requirements.txt || (echo 依赖安装失败 & pause & exit /b 1)
echo [3/3] 准备配置文件（已存在则不覆盖）...
if not exist config\settings.yaml copy config\settings.example.yaml config\settings.yaml >nul
if not exist config\categories.yaml copy config\categories.example.yaml config\categories.yaml >nul
python -m pytest -q
echo.
echo 安装完成。请：
echo   1. 核实 config\settings.yaml 中的模型价格
echo   2. 按你的工序修改 config\categories.yaml
echo   3. 设置密钥：setx DASHSCOPE_API_KEY "你的密钥"  然后重新打开窗口
pause
