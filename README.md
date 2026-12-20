# ЭкоПарк · планирование утилизации оборудования

Локальная учебная система по дисциплине «Экология данных». В ней ведут реестр, проверяют кандидатов на утилизацию, сравнивают жадный и целочисленный календарные планы, согласуют передачу и ведут план-факт. PostgreSQL хранит записи и версии, Redis обслуживает очередь RQ. Данные и коэффициенты демонстрации учебные.

## Подготовка Ubuntu WSL2 или Linux

Все команды выполняются в Ubuntu WSL2 или Linux. На Windows откройте Ubuntu командой `wsl -d Ubuntu`. Для новой среды используйте проект из домашнего каталога Linux, дисковую папку `/mnt/c/…` также можно открыть из WSL. Основная проверенная конфигурация — Ubuntu 26.04, Python 3.11, PostgreSQL 18, Redis 8. Схема поддерживает PostgreSQL 15 и новее.

```bash
sudo apt update
sudo apt install postgresql redis-server coinor-cbc python3-venv
sudo service postgresql start
sudo service redis-server start
pg_isready
redis-cli ping
```

Если доступен `python3.11`, выполните `python3.11 -m venv .venv-linux`. В Ubuntu с другой системной версией установите 3.11 отдельно. Проверенный вариант через uv:

```bash
python3 -m venv ~/.disposal-tools
~/.disposal-tools/bin/pip install uv
~/.disposal-tools/bin/uv python install 3.11
~/.disposal-tools/bin/uv venv --seed --python 3.11 .venv-linux
```

```bash
source .venv-linux/bin/activate
python --version
python -m pip install -r requirements.txt -r requirements-dev.txt
python -c 'from pulp import PULP_CBC_CMD; print(bool(PULP_CBC_CMD().available()))'
```

## Базы и конфигурация

Откройте psql администратора командой `sudo -u postgres psql`. Создайте одну непривилегированную роль и три базы. Пароль задайте интерактивно.

```sql
CREATE ROLE disposal LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE;
\password disposal
CREATE DATABASE disposal OWNER disposal;
CREATE DATABASE disposal_test OWNER disposal;
CREATE DATABASE disposal_restore OWNER disposal;
\q
```

PostgreSQL и Redis используйте на локальных адресах. Убедитесь, что Redis имеет `bind 127.0.0.1 ::1` и `protected-mode yes` и не доступен через внешние интерфейсы. При настройке парольного доступа укажите его в локальном REDIS_URL. Redis DB 4 выделена приложению, DB 5 — проверкам.

```bash
umask 077
cp .env.example .env
```

Заполните URL трёх баз. Формат `postgresql+psycopg://disposal:<пароль>@127.0.0.1:5432/disposal`. Для двух остальных URL меняется имя базы. Специальные символы в пароле кодируются как компоненты URL. При peer-аутентификации для роли с тем же именем, что и учётная запись Linux, подходит локальный Unix-сокет `postgresql+psycopg:///disposal`. Используйте отдельное случайное значение для каждого ключа. Команда генерирует их в локальном терминале:

```bash
python -c 'from secrets import token_urlsafe; [print(name + "=" + token_urlsafe(32)) for name in ("SECRET_KEY", "FILE_ENCRYPTION_KEY", "BACKUP_ENCRYPTION_KEY")]'
```

Скопируйте значения в `.env`. Параметры `AUTHOR_*` отображаются на странице «Об авторе». Отсутствующие сведения отображаются как «Не заполнено». `DEFAULT_TIMEZONE` задаёт дату для форм исполнения. Системные отметки времени хранятся с часовой зоной.

## Миграции и запуск

```bash
alembic upgrade head
DATABASE_URL="$(python -c 'from app.config import settings; print(settings().restore_database_url)')" alembic upgrade head
python -m app.cli create-admin
python -m app.cli seed-demo --seed 42
```

`create-admin` спрашивает пароль в терминале. `seed-demo` создаёт учебные аккаунты `demo_planner`, `demo_approver`, `demo_admin` и однократно выводит их пароли. Повторный запуск оставляет действующие пароли и объекты без изменений. Дата оценки демонстрационного набора — **2026-01-01**.

В двух терминалах с активированным виртуальным окружением:

```bash
python -m app.cli worker
```

```bash
python -m uvicorn app.main:app --host 127.0.0.1 --port 8000
```

Откройте **http://127.0.0.1:8000**. Проверьте `curl http://127.0.0.1:8000/health`. Для API используйте `/openapi.json`. После входа на `/auth/session` можно получить CSRF-токен для запросов API, заголовок `X-CSRF-Token` обязателен для изменений. Остановить свои процессы можно сочетанием Ctrl+C.

Если /health отвечает, а вход или реестр возвращают 503, проверьте правильность PostgreSQL URL и `alembic current`. При ошибке очереди проверьте `redis-cli ping`, Redis DB, запустите worker и используйте «Повторить неудачную попытку». При ошибке CBC проверьте команду `PULP_CBC_CMD().available()` и права запуска. Запуск проекта с нативным Redis на Windows не проверялся.

## Тесты, демонстрация и эксплуатация

```bash
python -m pytest -q
python -m app.cli experiment --seed 42 --as-of 2026-01-01 --count 500 --output var/experiment
```

Тесты создают временные схемы только в настроенных отдельных тестовой и restore БД. Если служба отсутствует, интеграционные проверки пропускаются с пояснением. Браузерная проверка в свежих схемах запускается отдельно после установки инструментов:

```bash
python -m pip install -r requirements-browser.txt
python -m playwright install --with-deps chromium
python -m scripts.browser_smoke
```

Для регулярного автоматического архивирования установите правило в интерфейсе. Можно запланировать ежедневный запуск команды `python -m app.cli retention`, например строкой crontab `0 2 * * * cd /home/student/disposal && .venv-linux/bin/python -m app.cli retention >> var/retention.log 2>&1`. Создайте `var` перед включением cron и подставьте свой путь. Для ручного запуска есть кнопка «Выполнить архивирование» и та же команда.

Для контролируемого локального импорта поместите файл в каталог `APP_DATA_DIR/incoming`, затем запустите `python -m app.cli import-local fleet.csv --key inventory --planner demo_planner`. Для автоматического подтверждения валидного файла при первом запуске добавьте `--confirm`. Через браузер доступен отдельный шаг подтверждения.

- [Сценарий защиты](docs/DEMO.md)
- [Архитектура и ERD](docs/ARCHITECTURE.md)
- [Методика оценки и MILP](docs/METHODOLOGY.md)
- [Справочник данных и формат импорта](docs/DATA_DICTIONARY.md)
- [Эксперименты и результаты](docs/EXPERIMENTS.md)
- [Защита и восстановление](docs/SECURITY_AND_BACKUP.md)
- [Трассировка требований](docs/REQUIREMENTS_TRACEABILITY.md)
