@echo off
chcp 65001 >nul
title Сборка GameOptimizer.exe
echo ============================================
echo   Сборка GameOptimizer.exe (нужен Python)
echo ============================================

python --version >nul 2>&1
if errorlevel 1 (
    echo [ОШИБКА] Python не найден. Установите его с python.org и поставьте галочку "Add to PATH".
    pause
    exit /b 1
)

echo [1/3] Установка зависимостей...
python -m pip install --upgrade pip >nul
python -m pip install customtkinter psutil pillow pyinstaller
if errorlevel 1 (
    echo [ОШИБКА] Не удалось установить зависимости.
    pause
    exit /b 1
)

echo [2/3] Сборка exe...
python -m PyInstaller --noconfirm --clean GameOptimizer.spec
if errorlevel 1 (
    echo [ОШИБКА] Сборка не удалась. Смотрите папку build\ и текст выше.
    pause
    exit /b 1
)

echo [3/3] Готово!
echo.
echo   Ваш файл:  %cd%\dist\GameOptimizer.exe
echo   Просто дважды кликните по нему — программа сама запросит права администратора.
echo.
pause
