# Архитектура

Браузер обращается к одному серверу FastAPI. Веб-страницы и API работают с сервисами приложения, которые записывают данные в PostgreSQL. Отдельный процесс получает задания из Redis, запускает независимое расчётное ядро и сохраняет результаты в PostgreSQL.

Границы доверия проходят между браузером и HTTP, процессами приложения и локальными службами, а также между загруженным файлом и управляемым хранилищем. Угрозы включают подмену роли, подделку запросов, одновременное утверждение двух конфликтующих планов, повреждение копии и попытку загрузить неподдерживаемый файл. Гость видит только минимальный ответ о состоянии сервера.

```mermaid
flowchart LR
    Browser["Браузер · Jinja2, Bootstrap, Plotly"] --> Web["FastAPI · страницы и REST"]
    Web --> Pg[("PostgreSQL · реестр, снимки, решения, аудит")]
    Web --> Redis[("Redis · задания и прогресс")]
    Redis --> Worker["Отдельный RQ worker"]
    Worker --> Core["Оценка, baseline, CBC и валидатор"]
    Worker --> Pg
    Web --> Files["Управляемые шифрованные исходники и копии"]
    Files --> Restore[("Выделенная БД восстановления")]
```

## Связи таблиц

Код справочника или числовой ID служит первичным ключом основных таблиц. У версий и активных резервирований дополнительно проверяется уникальность составных ключей. На диаграмме показаны основные FK, в том числе ссылки на сохранённые снимки данных.

```mermaid
erDiagram
    users ||--o{ web_sessions : opens
    users ||--o{ source_datasets : owns
    users ||--o{ audit_log : acts
    source_datasets ||--o{ source_versions : contains
    source_versions ||--o{ import_runs : validates
    import_runs ||--o{ import_errors : reports
    source_versions o|--o{ assets : originates
    equipment_categories ||--o{ assets : classifies
    departments ||--o{ assets : manages
    locations ||--o{ assets : houses
    assets ||--o{ asset_inspections : inspected
    assets ||--o{ asset_status_history : versions
    methodology_versions ||--o{ assessment_runs : configures
    assessment_runs ||--o{ asset_assessments : snapshots
    assessment_runs ||--o{ recommendations : explains
    assets ||--o{ asset_assessments : evaluated
    source_versions o|--o{ asset_assessments : provenance
    assessment_runs ||--o{ plan_scenarios : feeds
    plan_scenarios ||--o{ scenario_limits : limits
    plan_scenarios ||--o{ plan_runs : calculates
    plan_runs ||--o{ plan_items : schedules
    plan_runs ||--o{ plan_metrics : measures
    plan_runs ||--o{ approvals : decides
    asset_assessments ||--o{ plan_items : freezes
    contractors ||--o{ contractor_categories : accepts
    contractors ||--o{ contractor_locations : serves
    contractors ||--o{ contractor_rates : prices
    contractors ||--o{ contractor_capacities : limits
    contractors ||--o{ plan_items : assigned
    plan_items ||--o{ execution_events : logs
    plan_items ||--o| active_reservations : reserves
    assets ||--o| active_reservations : exclusive
    users ||--o{ lifecycle_requests : requests
    storage_settings ||--o{ storage_snapshots : values
    backup_records o|--o{ backup_records : parent
```

## Исполнение и устойчивость

```mermaid
stateDiagram-v2
    [*] --> draft
    draft --> calculated
    calculated --> submitted
    submitted --> returned
    returned --> draft: новая ревизия
    submitted --> approved
    approved --> in_execution
    in_execution --> completed
    approved --> cancelled
    in_execution --> cancelled
```

В PostgreSQL отдельно отслеживаются очередь расчёта, состояние плана, состояния позиций и история событий. По этапам исполнения позиция проходит planned → prepared → handed_over → completion_pending → completed. Факт передачи переводит запись оборудования в handed_over, подтверждение — в disposed. Отложенная или отменённая неисполненная позиция освобождает резервирование. Ревизия получает свой сценарий и проходит новое согласование.

Фиксация общего ресурса происходит в одной транзакции под advisory lock. Перед утверждением система повторяет проверки версий и ёмкости. Уникальность активного резервирования задаётся первичным ключом asset_id. Состояние задания и результаты хранятся в PostgreSQL, а воркер обновляет прогресс в Redis. В Linux дочерний процесс RQ открывает новые соединения с PostgreSQL после fork. В Windows обработчик RQ запускает отдельный процесс Python и включает его вместе с решателем CBC в группу процессов Windows Job Object. При превышении лимита времени обработчик завершает группу. Пока идёт расчёт, обработчик обновляет в Redis отметку активности каждые пять секунд. Если она истекла, приложение помечает прерванное задание как неудачное и разрешает повтор.

Уровень готовности восстанавливается после недоступности очереди через повтор расчёта. Параметры, снимок и результат ранее завершённого расчёта остаются историческими. Для внешних файлов, сессий, модели данных и резервирования границы и остаточные риски описаны в [разделе безопасности](SECURITY_AND_BACKUP.md).

Для пояснительной записки выбор PostgreSQL можно обосновать связностью инвентаризации, осмотров, сценариев и событий. FK и контроль уникальности важны при согласовании, а транзакционные блокировки обеспечивают один результат параллельного решения по общим ресурсам. SQLite упростил бы развёртывание одного процесса, при этом сценарий с отдельным сервером и фоновым обработчиком требует другого протокола параллельной записи. Redis подходит для короткоживущих задач и прогресса. SQL-схема длительного хранения обеспечивает проверяемый аудит и согласованное резервирование.
