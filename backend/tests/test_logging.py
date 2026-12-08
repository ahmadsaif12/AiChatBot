from app.core.logging import redact_event


def test_redact_event_removes_nested_secrets() -> None:
    result = redact_event(
        None,
        "info",
        {
            "token": "must-not-appear",
            "context": {"api_key": "must-not-appear"},
            "message": "Authorization: Bearer super-secret",
        },
    )

    assert result["token"] == "[REDACTED]"
    assert result["context"]["api_key"] == "[REDACTED]"
    assert "super-secret" not in result["message"]
