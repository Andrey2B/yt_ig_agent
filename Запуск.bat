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

echo ============================================================
echo  Dossier Agent - сбор досье из открытых источников
echo ============================================================
set "PERSON="
set /p PERSON="  ФИО человека [Enter = Илья Варламов]: "
if not defined PERSON set "PERSON=Илья Варламов"
set "IGUSER="
set /p IGUSER="  Instagram-ник без @ [Enter = автопоиск по ФИО]: "
echo.

if exist "data\ig_posts.txt" (
    echo  Найден data\ig_posts.txt - подключу, если он от этого человека.
    if defined IGUSER (
        python main.py --name "%PERSON%" --ig "%IGUSER%" --import-ig data/ig_posts.txt
    ) else (
        python main.py --name "%PERSON%" --import-ig data/ig_posts.txt
    )
) else (
    if defined IGUSER (
        python main.py --name "%PERSON%" --ig "%IGUSER%"
    ) else (
        python main.py --name "%PERSON%"
    )
)

:done
echo.
echo ============================================================
echo Готово. Окно можно закрыть или нажмите любую клавишу.
pause
