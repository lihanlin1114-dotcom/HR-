@echo off
chcp 65001 >nul
setlocal EnableExtensions
cd /d "%~dp0"

if not defined HR_V2_PORT set "HR_V2_PORT=8501"

echo [V2] 正在检查运行环境...
set "BASE_PYTHON="

where py >nul 2>&1
if not errorlevel 1 (
    py -3 -c "import struct,sys; raise SystemExit(0 if (3,11) <= sys.version_info[:2] < (3,15) and struct.calcsize('P') * 8 == 64 else 1)" >nul 2>&1
    if not errorlevel 1 set "BASE_PYTHON=py -3"
)

if not defined BASE_PYTHON (
    where python >nul 2>&1
    if not errorlevel 1 (
        python -c "import struct,sys; raise SystemExit(0 if (3,11) <= sys.version_info[:2] < (3,15) and struct.calcsize('P') * 8 == 64 else 1)" >nul 2>&1
        if not errorlevel 1 set "BASE_PYTHON=python"
    )
)

if not defined BASE_PYTHON (
    echo [V2] 未找到兼容的 64 位 Python。
    echo [V2] 请安装 Python 3.11 至 3.14 的 64 位版本，并勾选“Add Python to PATH”。
    echo [V2] 下载地址：https://www.python.org/downloads/windows/
    pause
    exit /b 1
)

if exist ".venv\Scripts\python.exe" (
    ".venv\Scripts\python.exe" -c "import struct,sys; raise SystemExit(0 if (3,11) <= sys.version_info[:2] < (3,15) and struct.calcsize('P') * 8 == 64 else 1)" >nul 2>&1
    if errorlevel 1 (
        echo [V2] 现有 .venv 与本程序不兼容。
        echo [V2] 请先关闭程序，将 .venv 文件夹改名后重新双击本文件。
        pause
        exit /b 1
    )
) else (
    echo [V2] 首次运行，正在创建项目独立环境 .venv ...
    %BASE_PYTHON% -m venv ".venv"
    if errorlevel 1 (
        echo [V2] 创建虚拟环境失败。请确认 Python 安装包含 venv 组件，并检查目录写入权限。
        pause
        exit /b 1
    )
)

set "VENV_PYTHON=.venv\Scripts\python.exe"

"%VENV_PYTHON%" -c "import keyring,pandas,streamlit; from importlib.util import find_spec; raise SystemExit(0 if streamlit.__version__ == '1.59.2' and hasattr(streamlit, 'pdf') and find_spec('streamlit_pdf') else 1)" >nul 2>&1
if errorlevel 1 (
    echo [V2] 正在安装已锁定的运行依赖，首次运行可能需要数分钟...
    "%VENV_PYTHON%" -m pip install --disable-pip-version-check -r "requirements-lock.txt"
    if errorlevel 1 (
        echo [V2] 依赖安装失败。请检查网络、代理设置和磁盘空间后重试。
        echo [V2] 也可在当前目录手动运行：.venv\Scripts\python.exe -m pip install -r requirements-lock.txt
        pause
        exit /b 1
    )
)

"%VENV_PYTHON%" -c "import socket,sys; p=sys.argv[1]; raise SystemExit(0 if p.isdigit() and 1 <= int(p) <= 65535 else 1)" "%HR_V2_PORT%" >nul 2>&1
if errorlevel 1 (
    echo [V2] HR_V2_PORT 必须是 1 到 65535 之间的端口号，当前值：%HR_V2_PORT%
    pause
    exit /b 1
)

"%VENV_PYTHON%" -c "import socket,sys; s=socket.socket(); s.setsockopt(socket.SOL_SOCKET,socket.SO_EXCLUSIVEADDRUSE,1); code=s.connect_ex(('127.0.0.1',int(sys.argv[1]))); s.close(); raise SystemExit(1 if code == 0 else 0)" "%HR_V2_PORT%" >nul 2>&1
if errorlevel 1 (
    echo [V2] 端口 %HR_V2_PORT% 已被占用。若程序已经启动，请直接访问 http://127.0.0.1:%HR_V2_PORT%
    echo [V2] 也可先运行 set HR_V2_PORT=8502，再重新启动。
    pause
    exit /b 1
)

echo [V2] 正在启动 HR 简历筛选助手：http://127.0.0.1:%HR_V2_PORT%
"%VENV_PYTHON%" -m streamlit run "v2_app.py" --server.address=127.0.0.1 --server.port=%HR_V2_PORT% --server.runOnSave=false --browser.gatherUsageStats=false --client.showErrorDetails=false
if errorlevel 1 (
    echo [V2] 程序异常退出，请查看上方提示或 logs 目录中的脱敏日志。
    pause
    exit /b 1
)

endlocal
