# Планирование утилизации вычислительного оборудования

Локальный учебный проект по дисциплине «Экология данных». Требуется Python 3.11. Поддерживаемый способ запуска — Linux или Ubuntu в WSL2. В WSL выполняйте все команды и держите виртуальное окружение и данные внутри файловой системы Linux.

```bash
sudo apt install postgresql redis-server coinor-cbc python3.11-venv
sudo service postgresql start
sudo service redis-server start
pg_isready
redis-cli ping
python3.11 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt -r requirements-dev.txt
cp .env.example .env
```

Создайте роль без административных привилегий и три локальные базы. Задайте пароль интерактивно.

```sql
CREATE ROLE disposal LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE;
\password disposal
CREATE DATABASE disposal OWNER disposal;
CREATE DATABASE disposal_test OWNER disposal;
CREATE DATABASE disposal_restore OWNER disposal;
```

Откройте psql администратора командой `sudo -u postgres psql`. В `.env` укажите адреса трёх баз в формате `postgresql+psycopg://disposal:<пароль>@127.0.0.1:5432/<имя_БД>`. Зарезервируйте отдельные Redis DB 4 и 5 для приложения и тестов. Укажите три отдельных значения, сгенерированных локально командой `python -c "from secrets import token_urlsafe; print(token_urlsafe(32))"`.

```bash
alembic upgrade head
python -m uvicorn app.main:app --host 127.0.0.1 --port 8000
python -m pytest
```

Проверка сервера — `curl http://127.0.0.1:8000/health`. Проверка CBC — `python -c 'from pulp import PULP_CBC_CMD; print(PULP_CBC_CMD().available())'`.
