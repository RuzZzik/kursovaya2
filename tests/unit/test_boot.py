from fastapi.testclient import TestClient

from app.main import app


def test_public_endpoints():
    client = TestClient(app)
    assert client.get("/health").json() == {"status": "ok"}
    assert "Планирование утилизации" in client.get("/").text
