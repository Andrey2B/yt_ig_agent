@echo off
chcp 65001 >nul
setlocal
set PYTHONUTF8=1
cd /d "%~dp0"

where python >nul 2>nul
if errorlevel 1 goto :nopython

python -c "import yaml, requests" >nul 2>nul
if not errorlevel 1 goto :deps_ok
echo Первый запуск: устанавливаю библиотеки...
python -m pip install -r requirements.txt
:deps_ok

if not "%~1"=="" goto :args

rem --- свежие посты Instagram из облака ---
set "IGF=data\ig_posts.txt"
if not exist "%SystemRoot%\System32\curl.exe" goto :nonet
if not exist "data" mkdir data
curl -sL --max-time 20 -o "%IGF%.tmp" "https://raw.githubusercontent.com/Andrey2B/yt_ig_agent/main/data/ig_posts.txt"
findstr /b /c:"# person:" "%IGF%.tmp" >nul 2>nul
if errorlevel 1 goto :nonet
move /y "%IGF%.tmp" "%IGF%" >nul
echo Свежие посты Instagram из облака загружены.
goto :keycheck

:nonet
del /q "%IGF%.tmp" >nul 2>nul
echo Облако недоступно - использую локальный файл постов, если он есть.

:keycheck
rem --- ключ LLM: спрашиваем один раз, сохраняем вне папки проекта ---
if defined ZAI_API_KEY goto :keyok
if exist "%USERPROFILE%\.dossier_agent_zai.key" goto :keyok
echo.
set /p OKEY="Вставь ключ Z.AI (z.ai, API Keys; Enter = пока без LLM): "
if not defined OKEY goto :keyok
>"%USERPROFILE%\.dossier_agent_zai.key" echo %OKEY%
echo Ключ сохранён: %USERPROFILE%\.dossier_agent_zai.key - больше не спрошу.
:keyok

:gotfile
echo ============================================================
echo  Dossier Agent - досье из открытых источников
echo ============================================================
set "PERSON="
set /p PERSON="ФИО человека [Enter = Илья Варламов]: "
if not defined PERSON set "PERSON=Илья Варламов"
set "IGUSER="
set /p IGUSER="Instagram-ник без @ [Enter = автопоиск по ФИО]: "
echo.

if not exist "%IGF%" goto :noimp
if defined IGUSER goto :impig
python main.py --name "%PERSON%" --import-ig data/ig_posts.txt
goto :done
:impig
python main.py --name "%PERSON%" --ig "%IGUSER%" --import-ig data/ig_posts.txt
goto :done

:noimp
if defined IGUSER goto :plainig
python main.py --name "%PERSON%"
goto :done
:plainig
python main.py --name "%PERSON%" --ig "%IGUSER%"
goto :done

:args
python main.py %*
goto :done

:nopython
echo Python не найден. Установите Python 3.10+ с сайта python.org
echo и отметьте галочку "Add python.exe to PATH".
pause
exit /b 1

:done
echo.
echo Готово. Окно можно закрыть или нажмите любую клавишу.
pause
