@echo off
chcp 65001 >nul
set PYTHONUTF8=1
cd /d "%~dp0"

where python >nul 2>nul
if errorlevel 1 (
    echo Python не найден. Установите Python 3.10+ с python.org
    echo и отметьте галочку "Add python.exe to PATH".
    pause
    exit /b 1
)

if not "%~1"=="" (
    python main.py %*
    goto :done
)

echo === Dossier Agent: Илья Варламов, Instagram @varlamov ===
echo.
if exist "data\ig_posts.txt" (
    echo Найден data\ig_posts.txt — импорт постов Instagram из облака.
    python main.py --name "Илья Варламов" --ig varlamov --import-ig data/ig_posts.txt
) else (
    python main.py --name "Илья Варламов" --ig varlamov
)

:done
echo.
echo ============================================================
echo Готово. Окно можно закрыть или нажмите любую клавишу.
pause
