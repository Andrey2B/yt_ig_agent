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

rem --- свежие посты Instagram из облака (GitHub), если репозиторий открыт ---
set "IGF=data\ig_posts.txt"
if not exist "%SystemRoot%\System32\curl.exe" goto :no_net
if not exist "data" mkdir data
curl -sL --max-time 20 -o "%IGF%.tmp" "https://raw.githubusercontent.com/Andrey2B/yt_ig_agent/main/data/ig_posts.txt"
findstr /b /c:"# person:" "%IGF%.tmp" >nul 2>nul
if errorlevel 1 goto :no_net
move /y "%IGF%.tmp" "%IGF%" >nul
echo  Свежие посты Instagram из облака загружены.
goto :got_file
:no_net
del /q "%IGF%.tmp" >nul 2>nul
echo  Облако недоступно - использую локальный файл постов (если есть).
:got_file

echo ============================================================
echo  Dossier Agent - сбор досье из открытых источников
echo ============================================================
set "PERSON="
set /p PERSON="  ФИО человека [Enter = Илья Варламов]: "
if not defined PERSON set "PERSON=Илья Варламов"
set "IGUSER="
set /p IGUSER="  Instagram-ник без @ [Enter = автопоиск по ФИО]: "
echo.

if exist "%IGF%" (
    echo  Подключаю посты Instagram из data\ig_posts.txt.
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
