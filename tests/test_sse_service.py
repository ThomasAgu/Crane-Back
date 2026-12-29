import json

from api.services.monitoring.sse_service import format_sse, get_new_log_lines


def test_format_sse_encodes_event_data_and_id():
    message = format_sse(
        {"value": "á"},
        event="alert",
        event_id="12",
    )

    assert message.startswith("id: 12\nevent: alert\n")
    assert json.loads(message.split("data: ", 1)[1].strip()) == {"value": "á"}
    assert message.endswith("\n\n")


def test_get_new_log_lines_returns_only_appended_lines():
    assert get_new_log_lines(
        ["one", "two"],
        ["one", "two", "three"],
    ) == ["three"]


def test_get_new_log_lines_handles_log_rotation():
    assert get_new_log_lines(
        ["old one", "old two"],
        ["new one", "new two"],
    ) == ["new one", "new two"]


def test_get_new_log_lines_returns_incremental_lines_without_duplicates():
    assert get_new_log_lines(
        ["one", "two"],
        ["two", "three", "three"],
    ) == ["three", "three"]
