@echo off
setlocal EnableExtensions

:: Configura UTF-8 para suportar acentuacao e icones do Rich no console do Windows
chcp 65001 >nul
set "PYTHONUTF8=1"
set "PYTHONIOENCODING=utf-8"

title IRIS - Imaging Resources and Integration System

:: Resolve os diretorios a partir da localizacao deste script (iris\scripts\iris.bat)
for %%I in ("%~dp0..") do set "IRIS_DIR=%%~fI"
for %%I in ("%IRIS_DIR%\..") do set "REPO_ROOT=%%~fI"
set "MAIN_SCRIPT=%IRIS_DIR%\main.py"

if not exist "%MAIN_SCRIPT%" (
    echo [ERRO] Arquivo principal nao encontrado em:
    echo        "%MAIN_SCRIPT%"
    pause
    exit /b 1
)

:: Prioriza .venv local (iris\.venv ou raiz\.venv), depois python/py do sistema
set "PYTHON_EXE="
if exist "%IRIS_DIR%\.venv\Scripts\python.exe" (
    set "PYTHON_EXE=%IRIS_DIR%\.venv\Scripts\python.exe"
) else if exist "%REPO_ROOT%\.venv\Scripts\python.exe" (
    set "PYTHON_EXE=%REPO_ROOT%\.venv\Scripts\python.exe"
) else (
    where python >nul 2>&1
    if not errorlevel 1 (
        set "PYTHON_EXE=python"
    ) else (
        where py >nul 2>&1
        if not errorlevel 1 (
            set "PYTHON_EXE=py"
        )
    )
)

if not defined PYTHON_EXE (
    echo [ERRO] Python nao encontrado no ambiente virtual ^(.venv^) nem no PATH do sistema.
    echo Instale o Python 3.10+ ou crie a .venv na raiz do projeto.
    pause
    exit /b 1
)

pushd "%IRIS_DIR%" >nul
if "%PYTHON_EXE%"=="py" (
    py -3 "%MAIN_SCRIPT%" %*
) else (
    "%PYTHON_EXE%" "%MAIN_SCRIPT%" %*
)
set "EXIT_CODE=%ERRORLEVEL%"
popd >nul

if not "%EXIT_CODE%"=="0" (
    echo.
    echo [IRIS] O programa encerrou com codigo de erro %EXIT_CODE%.
    pause
)

exit /b %EXIT_CODE%
