import io
import json
from pathlib import Path
from datetime import datetime

import pytest

from router.observability import request_log as request_logger


# The autouse fixture pins _current_log_time to datetime(2026, 6, 8, 12, 34),
# so every appended line carries this timestamp prefix (issue #262).
_PREFIX = "[2026-06-08 12:34:00.000]"


@pytest.fixture(autouse=True)
def reset_request_logger_cache(monkeypatch):
    monkeypatch.setattr(request_logger, "_LOG_PATH_CACHE", None)
    request_logger._REQUEST_LOG_FILE_CACHE.clear()
    request_logger.clear_request_log_buffers()
    monkeypatch.setattr(request_logger, "_current_log_time", lambda: datetime(2026, 6, 8, 12, 34))
    monkeypatch.delenv("LLM_ROUTER_VERBOSE_REQUEST_LOG", raising=False)


def test_append_request_log_writes_line(tmp_path, monkeypatch):
    monkeypatch.setitem(request_logger.APP_CONFIG, "log_path", str(tmp_path))

    request_logger.append_request_log(123, '{"event":"server_attempt"}')
    request_logger.flush_request_log(123)

    path = tmp_path / "2026" / "06" / "08" / "12" / "34" / "123.log"
    assert path.read_text(encoding="utf-8") == _PREFIX + ' {"event":"server_attempt"}\n'


def test_append_request_log_resolves_relative_path(tmp_path, monkeypatch):
    monkeypatch.setattr(request_logger, "BASE_DIR", tmp_path)
    monkeypatch.setitem(request_logger.APP_CONFIG, "log_path", "logs/requests")

    request_logger.append_request_log(123, '{"event":"multi_server_route"}')
    request_logger.flush_request_log(123)

    path = Path(tmp_path / "logs" / "requests" / "2026" / "06" / "08" / "12" / "34" / "123.log")
    assert path.read_text(encoding="utf-8") == _PREFIX + ' {"event":"multi_server_route"}\n'


def test_two_events_buffered_then_flushed_use_request_log_file(tmp_path, monkeypatch):
    monkeypatch.setitem(request_logger.APP_CONFIG, "log_path", str(tmp_path))

    request_logger.append_request_log(123, '{"event":"server_attempt"}')
    request_logger.append_request_log(123, '{"event":"upstream_error"}')
    request_logger.flush_request_log(123)

    path = tmp_path / "2026" / "06" / "08" / "12" / "34" / "123.log"
    assert path.read_text(encoding="utf-8") == (
        _PREFIX + ' {"event":"server_attempt"}\n'
        + _PREFIX + ' {"event":"upstream_error"}\n'
    )


def test_flush_request_log_drops_last_flush_bookkeeping_without_buffered_messages(tmp_path, monkeypatch):
    # Issue #378: the last event of most requests is written directly, so
    # flush_request_log() used to return before popping the registry entry.
    # The dict then grew by one entry per request for the worker's lifetime.
    monkeypatch.setitem(request_logger.APP_CONFIG, "log_path", str(tmp_path))

    for request_id in range(1, 101):
        request_logger.append_request_log(request_id, '{"event":"server_attempt"}')
        request_logger.flush_request_log(request_id)

    assert len(request_logger._BUFFERED_MESSAGES) == 0
    assert len(request_logger._BUFFERED_LAST_FLUSH) == 0


def test_last_flush_registry_is_bounded_for_events_after_final_flush(monkeypatch):
    # The chooser's on_response hook runs on response close, after the
    # request's final flush. Those late events may re-add a timestamp; the
    # registry must stay bounded even if nobody flushes them again.
    class DummyFile:
        def open(self, *args, **kwargs):
            return io.StringIO()

    monkeypatch.setattr(request_logger, "_request_log_file", lambda request_id, now=None: DummyFile())
    request_logger.clear_request_log_buffers()

    for request_id in range(1, request_logger._MAX_BUFFERED_REQUESTS + 101):
        request_logger.append_request_log(request_id, "first")
        request_logger.flush_request_log(request_id)
        request_logger.append_request_log(request_id, "late")  # response-close hook

    assert len(request_logger._BUFFERED_LAST_FLUSH) <= request_logger._MAX_BUFFERED_REQUESTS


def test_same_request_keeps_first_minute_bucket(tmp_path, monkeypatch):
    monkeypatch.setitem(request_logger.APP_CONFIG, "log_path", str(tmp_path))
    times = iter([
        datetime(2026, 6, 8, 12, 34),
        datetime(2026, 6, 8, 12, 35),
    ])
    monkeypatch.setattr(request_logger, "_current_log_time", lambda: next(times))

    request_logger.append_request_log(123, "first")
    request_logger.append_request_log(123, "second")
    request_logger.flush_request_log(123)

    first_path = tmp_path / "2026" / "06" / "08" / "12" / "34" / "123.log"
    second_path = tmp_path / "2026" / "06" / "08" / "12" / "35" / "123.log"
    # Each line keeps the time of its own event; only the file bucket is
    # pinned to the request's first minute.
    assert first_path.read_text(encoding="utf-8") == (
        "[2026-06-08 12:34:00.000] first\n[2026-06-08 12:35:00.000] second\n"
    )
    assert not second_path.exists()


def test_append_verbose_request_log_writes_pretty_full_json_body(tmp_path, monkeypatch):
    monkeypatch.setitem(request_logger.APP_CONFIG, "log_path", str(tmp_path))
    monkeypatch.setenv("LLM_ROUTER_VERBOSE_REQUEST_LOG", "1")
    request_body = {
        "model": "target-model",
        "messages": [
            {"role": "system", "content": "system prompt"},
            {"role": "developer", "content": "developer instructions"},
            {"role": "user", "content": "first user request"},
            {"role": "assistant", "content": "assistant response"},
            {"role": "tool", "content": "tool result"},
        ],
        "tools": [{"type": "function", "function": {"name": "secret_tool"}}],
    }

    request_logger.append_verbose_request_log(123, json.dumps(request_body).encode("utf-8"))
    request_logger.flush_request_log(123)

    log_files = list(tmp_path.rglob("123.log"))
    assert len(log_files) == 1
    log_text = log_files[0].read_text(encoding="utf-8")
    assert log_text.startswith(_PREFIX + " {")
    payload = json.loads(log_text[len(_PREFIX) + 1:])
    assert payload == {
        "event": "user_request",
        "request_id": 123,
        "body": request_body,
    }
    assert '\n  "body": {\n' in log_text


def test_append_verbose_request_log_disabled_by_default(tmp_path, monkeypatch):
    monkeypatch.setitem(request_logger.APP_CONFIG, "log_path", str(tmp_path))

    request_logger.append_verbose_request_log(123, b'{"messages":[{"role":"user","content":"hello"}]}')

    assert list(tmp_path.rglob("123.log")) == []
