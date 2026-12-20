import csv
import io
import json
from datetime import date
from decimal import Decimal
from typing import Literal

from fastapi.responses import Response
from openpyxl import Workbook
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.planning import AssessmentRun, PlanRun, PlanScenario
from app.services.common import audit, lock
from app.services.domain import Schema
from app.services.execution import plan_fact
from app.services.inventory import AssetFilters, asset_output, filtered_query
from app.services.planning import assessment_output, assessment_rows, comparison, get_row, plan_items, read_metrics, scenario_output

FORMAT = Literal["csv", "xlsx", "json"]


class Export(Schema):
    format: FORMAT = "xlsx"
    filters: AssetFilters = AssetFilters()


def safe_cell(value):
    if isinstance(value, Decimal):
        return value
    if isinstance(value, (list, dict)):
        return json.dumps(value, ensure_ascii=False, default=str)
    if isinstance(value, str) and value.lstrip().startswith(("=", "+", "-", "@")):
        try:
            if value.startswith("-"):
                decimal = Decimal(value)
                if decimal.is_finite():
                    return decimal
        except ArithmeticError:
            pass
        return "'" + value
    if isinstance(value, str) and value.startswith(("\r", "\t", "\n")):
        return "'" + value
    return value


def file_response(filename: str, content: bytes, kind: str) -> Response:
    return Response(content, media_type=kind, headers={"Content-Disposition": f'attachment; filename="{filename}"'})


def write_tables(filename: str, format_: FORMAT, sheets: list[tuple[str, list[dict]]], metadata: dict):
    if format_ == "json":
        return file_response(filename + ".json", json.dumps({"metadata": metadata, **dict(sheets)}, ensure_ascii=False,
                                                              indent=2, default=str).encode(), "application/json")
    if format_ == "xlsx":
        workbook = Workbook()
        workbook.remove(workbook.active)
        all_sheets = [*sheets, ("Параметры", [{"параметр": key, "значение": value} for key, value in metadata.items()])]
        for name, entries in all_sheets:
            sheet = workbook.create_sheet(name)
            if entries:
                columns = list(entries[0])
                sheet.append(columns)
                for entry in entries:
                    sheet.append([safe_cell(entry.get(col)) for col in columns])
                sheet.freeze_panes = "A2"
                sheet.auto_filter.ref = sheet.dimensions
            else:
                sheet.append(["Нет записей"])
        stream = io.BytesIO()
        workbook.save(stream)
        return file_response(filename + ".xlsx", stream.getvalue(), "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
    stream = io.StringIO(newline="")
    writer = csv.writer(stream)
    for name, entries in [*sheets, ("Параметры", [{"параметр": key, "значение": value} for key, value in metadata.items()])]:
        if len(sheets) > 1 or name == "Параметры":
            writer.writerow([name])
        if entries:
            columns = list(entries[0])
            writer.writerow(columns)
            writer.writerows([safe_cell(entry.get(key)) for key in columns] for entry in entries)
        writer.writerow([])
    return file_response(filename + ".csv", stream.getvalue().encode("utf-8-sig"), "text/csv; charset=utf-8")


def export(db: Session, actor_id: int, kind: str, format_: FORMAT, *, key=None, left=None, right=None, filters=None):
    lock(db)
    metadata = {"назначение": "Учебное моделирование", "дата выгрузки": date.today().isoformat()}
    filename = kind
    if kind == "registry":
        filters = filters or AssetFilters()
        query, snapshot = filtered_query(db, filters)
        rows = list(db.scalars(query))
        metadata.update({"объём": "Все страницы по заданным фильтрам", "фильтры": filters.model_dump(mode="json"),
                         "снимок оценки": snapshot, "единицы": "рубли, кг, Вт, ч/сут, месяцы"})
        sheets = [("Реестр", [asset_output(row) for row in rows])]
    elif kind == "rating":
        snapshot = get_row(db, AssessmentRun, key, "Снимок оценки")
        metadata.update(assessment_output(snapshot, db))
        metadata["объём"] = "Весь снимок оценки"
        rows = assessment_rows(db, key)
        sheets = [("Рейтинг", [
            {"инвентарный номер": row.snapshot["inventory_number"], "наименование": row.snapshot["name"],
             "приоритет, балл": row.result["score"]["priority"], "энергия, кВт·ч/мес": row.result["score"]["energy_kwh"],
             "допуск": row.eligible, "рекомендация": row.result["recommendation"], "причины": row.result["reasons"],
             "вклады, балл": row.result["score"]["contributions"]} for row in rows
        ])]
        filename += f"-{key}"
    elif kind == "comparison":
        report = comparison(db, left, right)
        metadata.update({"левая сторона": report["left_scenario"], "правая сторона": report["right_scenario"],
                         "одна база": report["compatible"]})
        sheets = [("Сравнение", report["rows"]), ("Левый календарь", report["left"]["metrics"].get("months", [])),
                  ("Правый календарь", report["right"]["metrics"].get("months", []))]
    else:
        run = get_row(db, PlanRun, key, "Расчёт")
        scenario = db.get(PlanScenario, run.scenario_id)
        metadata.update({"расчёт": run.id, "алгоритм": run.algorithm, "методика и сценарий": scenario_output(db, scenario),
                         "объём": "Весь снимок плана", "единицы": "рубли, кг, кВт·ч, баллы, балл-месяцы"})
        if kind == "fact":
            report = plan_fact(db, run.id)
            sheets = [("План-факт", report.pop("items")), ("Итоги", [report])]
        else:
            metrics = read_metrics(db, run.id)
            sheets = [("Позиции", plan_items(db, run.id)), ("Календарь", metrics.get("months", [])),
                      ("Показатели", [{"показатель": k, "значение": v} for k, v in metrics.items() if not isinstance(v, (list, dict))])]
        filename += f"-{key}"
    response = write_tables(filename, format_, sheets, metadata)
    audit(db, actor_id, "export", kind, key or "", format=format_)
    db.commit()
    return response
