import csv
import io

from openpyxl import load_workbook

from test_planning import D, demo_asset, new_assessment
from app.services.exports import safe_cell


def test_user_pages_and_reconciled_exports(client_for):
    client = client_for("planner")
    for route in ("/", "/registry", "/registry/new", "/sources", "/analysis", "/scenarios", "/plans", "/compare", "/about", "/method"):
        response = client.get(route)
        assert response.status_code == 200, (route, response.text)
    asset = client.post(D + "/assets", json=demo_asset("WEB-1")).json()
    assessment = new_assessment(client)
    assert client.get(f"/registry/{asset['id']}").status_code == 200
    assert "Рейтинг" in client.get(f"/analysis?selected={assessment}").text
    page = client.get(f"/scenarios?assessment={assessment}")
    assert page.status_code == 200 and "2026-01-01" in page.text, page.text
    report = client.post(f"/api/assessments/{assessment}/export", json={"format": "xlsx"})
    assert report.status_code == 200
    workbook = load_workbook(io.BytesIO(report.content))
    sheet = list(workbook["Рейтинг"].values)
    assert sheet[1][0] == "WEB-1"
    result = client.get(f"/api/assessments/{assessment}/results").json()["items"][0]
    assert sheet[1][2] == result["result"]["score"]["priority"]
    template = client.get("/api/imports/template.xlsx")
    assert template.status_code == 200
    assert next(load_workbook(io.BytesIO(template.content)).active.values)[0] == "inventory_number"
    csv_export = client.post("/api/assets/export", json={"format": "csv", "filters": {"q": "WEB-1"}})
    records = list(csv.reader(io.StringIO(csv_export.content.decode("utf-8-sig"))))
    assert records[1][0] == "WEB-1"
    assert client.post("/api/assets/export", json={"format": "csv"}, headers={"x-csrf-token": ""}).status_code == 403
    assert safe_cell("=1+2") == "'=1+2"
    assert safe_cell("  @SUM(1,2)") == "'  @SUM(1,2)"
