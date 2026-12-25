@echo off
chcp 65001 >nul
title GameOptimizer (режим разработки)
python main.py
if errorlevel 1 (
    echo.
    echo Не хватает библиотек? Выполните:  pip install -r requirements.txt
    pause
)
