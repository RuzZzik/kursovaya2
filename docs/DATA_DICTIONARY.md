# Данные и импорт

Шаблон доступен по `GET /api/imports/template.csv` после входа. CSV читается в UTF-8 с BOM или без него, разделитель — запятая, числа — с десятичной точкой, даты — ISO YYYY-MM-DD. Для XLSX используется один лист с той же шапкой. Формулы, макросы и внешние ссылки запрещены. Лимит — 8 МиБ и 5 000 строк. Файлы браузера не содержат локальных дат ОС. Для `import-local` приложение берёт доступные даты из метаданных файловой системы.

Обязательные колонки — inventory_number, name, category, department, location, purchase_date, normative_life_months, mass_kg. Коды справочников доступны в API и интерфейсе. Дополнительные поля из шаблона содержат даты, статус, баллы состояния, признаки готовности, реквизиты учётной записи, условия ремонта, стоимость и массу. Суффиксы _rub, _kg, _watts, _hours_per_day и _months задают единицы.

Состояния — working (3–5), repairable (1–2), unrepairable (0), unknown (NULL). Для выключенной техники указываются нулевые часы питания. Строки с одинаковыми инвентарными номерами требуют разбирательства. Предпросмотр показывает отличающиеся поля, а подтверждение повторно проверяет всю загрузку. Изменения вносятся через карточку и сохраняют предыдущие версии.

| Таблицы | Содержимое |
|---|---|
| users, web_sessions, login_throttle | Роли, хеши паролей, ключи сеансов в виде хешей и ограничение входа |
| departments, locations, equipment_categories | Коды, наименования, версии и нормы категорий |
| source_datasets, source_versions | Логический источник, версии, размеры, время, два SHA-256, ссылка на зашифрованный артефакт, параметры генерации |
| import_runs, import_errors | Предпросмотр, автор, строки, ошибки, результат подтверждения |
| assets, asset_inspections, asset_status_history | Инвентарный реестр, осмотры и снимки изменений |
| audit_log | Автор, вид действия, результат, объект, дата и безопасные сведения |
| contractors, contractor_categories, contractor_locations, contractor_rates, contractor_capacities | Версионируемые области допуска, тарифы, месяцы и лимиты |
| methodology_versions, global_method, assessment_runs, asset_assessments, recommendations | Конфигурация оценки, снимки, компоненты, решение и рекомендации |
| plan_scenarios, scenario_limits, plan_runs | Сценарий, версия, лимиты, входы, попытки и статусы расчёта |
| plan_items, plan_metrics, approvals, active_reservations, execution_events | Позиции, цена в рублях, масса в кг, показатели, согласования и подтверждения |
| lifecycle_requests, retention_rules, storage_settings, storage_snapshots | Правила и решения о хранении, измеренный объём и коэффициенты |
| backup_records | Каталог локальных архивов, зависимость по parent_id, SHA-256 и результаты проверки |
