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
goto :gotfile

:nonet
del /q "%IGF%.tmp" >nul 2>nul
echo Облако недоступно - использую локальный файл постов, если он есть.

:gotfile
echo ============================================================
echo  Dossier Agent - досье из открытых источников
echo ============================================================
rem --- имя по умолчанию: строка # person: из файла постов (смена человека в Actions)
set "PERSON="
set "P2="
if exist "%IGF%" for /f "usebackq tokens=1* delims=:" %%A in (`findstr /b /c:"# person:" "%IGF%"`) do set "PERSON=%%B"
if defined PERSON for /f "tokens=*" %%A in ("%PERSON%") do set "PERSON=%%A"
if not defined PERSON goto :askname
echo Нашёл в файле постов: %PERSON%
set /p P2="ФИО человека [Enter = %PERSON%]: "
if defined P2 set "PERSON=%P2%"
goto :nameok
:askname
set /p PERSON="ФИО человека [Enter = Илья Варламов]: "
if not defined PERSON set "PERSON=Илья Варламов"
:nameok
set "IGUSER="
set /p IGUSER="Instagram-ник без @ [Enter = автопоиск по ФИО]: "
echo.
echo ============================================================
echo   Режим:  Enter = облако (GitHub, рекомендую)   L = локально
echo ============================================================
set "MODE="
set /p MODE="Режим [Enter = облако]: "
if /i "%MODE%"=="L" goto :local
goto :cloud

:cloud
echo Облачный прогон: %PERSON% — сбор и оценка идут на GitHub, жди 5-30 минут.
python cloud_run.py --name "%PERSON%" --ig "%IGUSER%"
if errorlevel 1 goto :cloudfail
goto :done

:cloudfail
echo.
echo Облачный прогон не запустился. Проверь:
echo  1) вся папка залита в репозиторий (нужен .github/workflows/dossier.yml);
echo  2) секрет ZAI_API_KEY: репозиторий - Settings - Secrets and variables - Actions;
echo  3) журнал: https://github.com/Andrey2B/yt_ig_agent/actions
echo Локально вручную: python main.py --name "%PERSON%" --import-ig data/ig_posts.txt
goto :done

:local
rem --- ключ LLM (нужен только локально): спрашиваем один раз ---
if defined AGENTROUTER_API_KEY goto :keyok
if exist "%USERPROFILE%\.dossier_agent_agentrouter.key" goto :keyok
echo.
set /p OKEY="Вставь ключ Agent Router (sk-..., консоль agentrouter.org; Enter = без LLM): "
if not defined OKEY goto :keyok
>"%USERPROFILE%\.dossier_agent_agentrouter.key" echo %OKEY%
echo Ключ сохранён: %USERPROFILE%\.dossier_agent_agentrouter.key - больше не спрошу.
:keyok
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
