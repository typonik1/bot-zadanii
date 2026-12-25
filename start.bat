@echo off
REM Скрипт запуска бота для Windows

REM Активация виртуального окружения (если используется)
REM call venv\Scripts\activate

REM Установка зависимостей
pip install -r requirements.txt

REM Запуск бота
python bot.py

pause
