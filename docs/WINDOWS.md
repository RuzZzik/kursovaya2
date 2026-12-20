# Нативный запуск в Windows

Проект можно запускать из PowerShell. Web, worker, PostgreSQL и Redis-совместимый Memurai работают в Windows. Для сборки Python используйте 64-битный Python 3.11.

## Окружение

Из корня проекта выполните:

```powershell
py -3.11 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt -r requirements-dev.txt
```

Используйте установленный локальный PostgreSQL 15 или новее. Для трёх URL укажите разные базы. При работе через существующего пользователя `postgres` пример подготовки баз в psql или pgAdmin:

```sql
CREATE DATABASE disposal_windows OWNER postgres;
CREATE DATABASE disposal_windows_test OWNER postgres;
CREATE DATABASE disposal_windows_restore OWNER postgres;
```

Если эти базы уже подготовлены, продолжите с конфигурации. Скопируйте `.env.windows.example` в `.env.windows` и заполните соответствующие URL. Пример формата — `postgresql+psycopg://postgres:<пароль>@127.0.0.1:5432/disposal_windows`. Пароль с символами URL кодируется как его компонент. Сохраните локально три разных случайных значения для полей ключей, которые выводит команда:

```powershell
.\.venv\Scripts\python.exe -c "from secrets import token_urlsafe; [print(name + '=' + token_urlsafe(32)) for name in ('SECRET_KEY', 'FILE_ENCRYPTION_KEY', 'BACKUP_ENCRYPTION_KEY')]"
```

Профиль Windows выбирается автоматически на Windows, если этот файл существует. Параметр `-Profile` у PowerShell-скрипта позволяет указать другой файл. Настройте очередь на выделенные Redis DB 4 и 5 или укажите свои параметры. Храните профиль с паролем локально, в каталоге с ограниченным доступом.

## Memurai

Для учебной системы подойдёт Memurai Developer. Если Memurai уже установлен и слушает 127.0.0.1:6379, используйте его. Можно также запускать опубликованный разработчиком переносимый NuGet-пакет Memurai Developer. Проверенная версия — 4.1.7. [Установка Memurai](https://docs.memurai.com/en/installation) · [Пакет MemuraiDeveloper](https://www.nuget.org/packages/MemuraiDeveloper/4.1.7)

```powershell
New-Item -ItemType Directory -Force var | Out-Null
curl.exe --fail --location --output var/memurai-developer.zip https://api.nuget.org/v3-flatcontainer/memuraideveloper/4.1.7/memuraideveloper.4.1.7.nupkg
$memurai = Join-Path $env:LOCALAPPDATA 'EcoPark\Memurai'
Expand-Archive -LiteralPath var/memurai-developer.zip -DestinationPath $memurai
Get-AuthenticodeSignature -LiteralPath (Join-Path $memurai 'tools\memurai.exe')
.\start-windows.ps1 -Mode Redis
```

Последняя команда держит очередь на переднем плане. Сервер слушает `127.0.0.1:6379` и хранит журнал AOF в `%LOCALAPPDATA%\EcoPark\RedisData`. Сам проект может находиться в папке с кириллицей. Для переносимого Memurai 4.1.7 выберите пути к программе и её данным только с символами ASCII. При проверке путь с кириллицей приводил к зависанию фонового сохранения. Если имя профиля Windows содержит кириллицу, распакуйте сервер в доступный для записи каталог, например `C:\EcoPark\Memurai`, и запустите его командой `.\start-windows.ps1 -Mode Redis -MemuraiPath C:\EcoPark\Memurai\tools\memurai.exe -RedisDataDir C:\EcoPark\RedisData`.

Memurai Developer предназначен для разработки и тестирования. Через 10 суток непрерывной работы он останавливается, после чего его можно запустить снова. [Условия Developer Edition](https://www.memurai.com/get-memurai)

## Миграции и запуск

```powershell
.\start-windows.ps1 -Mode Migrate
.\start-windows.ps1 -Mode Demo
```

Первая команда выполняет миграции приложения в рабочую базу и заранее подготовленную базу восстановления. Вторая создаёт учебные аккаунты, исполнителей и 500 объектов и один раз показывает пароли аккаунтов. Можно создать дополнительного администратора интерактивно командой `.\.venv\Scripts\python.exe -m app.cli create-admin`.

Запустите worker и web в двух окнах PowerShell:

```powershell
.\start-windows.ps1 -Mode Worker
```

```powershell
.\start-windows.ps1 -Mode Web
```

Откройте **http://127.0.0.1:8000**. Для другого порта сервера задайте `-Port` вместе с `-Mode Web`. Остановите процессы клавишами Ctrl+C в их окнах.

## Проверки

Для воспроизведения эксперимента на 500 объектах выполните `.\start-windows.ps1 -Mode Experiment`. Результаты восьми сценариев для двух методов сохраняются в `var/windows/experiment/results.csv` и `results.json`.

```powershell
.\start-windows.ps1 -Mode Test
.\.venv\Scripts\python.exe -m pip install -r requirements-browser.txt
.\.venv\Scripts\python.exe -m playwright install chromium
.\start-windows.ps1 -Mode Smoke
```

Вместо скачивания Chromium можно указать путь установленного Chrome в переменной `DISPOSAL_CHROMIUM_EXECUTABLE`. Сквозная проверка сама запускает Uvicorn и worker и применяет миграции в свежих схемах отдельных тестовых баз. Данные работающего приложения отделены от проверки.

На Windows RQ принимает задания через `SimpleWorker`, а Python-расчёт и CBC выполняются внутри управляемой группы процессов Windows. Таймаут завершает всю группу. В Redis сохраняется отметка о работе наблюдающего процесса, по которой приложение восстанавливает состояние прерванного задания. [Типы worker RQ](https://python-rq.org/docs/workers/)
