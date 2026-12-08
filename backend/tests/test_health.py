from fastapi.testclient import TestClient

from app.main import create_app


def test_health_check_returns_liveness_payload() -> None:
    with TestClient(create_app()) as client:
        response = client.get("/health")

    assert response.status_code == 200
    payload = response.json()
    assert payload["status"] == "ok"
    assert payload["service"] == "backend"
    assert payload["timestamp"].endswith("Z") or "+00:00" in payload["timestamp"]
