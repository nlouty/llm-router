from router.forwarding.contracts import Usage
from router.forwarding.ledger import RequestLedger
from router.repositories.requests import (
    LLM_CHOOSING_IP_ID,
    LLM_CHOOSING_USER_AGENT,
    RequestRepository,
    VLLM_ID_MAX_LENGTH,
)


def test_record_attempt_persists_prefix_cache_and_last_match():
    record = RequestRepository.create_processing(
        ip_id=1,
        model_id=7,
        is_stream=False,
        user_agent="pytest",
    )

    RequestRepository.record_attempt(
        record,
        target_pod_ip="http://10.0.0.1:8000",
        attempt_count=1,
        prefix_cache=0.75,
        last_match=12345,
    )

    record.refresh_from_db()

    assert record.target_pod_ip == "http://10.0.0.1:8000"
    assert record.attempt_count == 1
    assert record.prefix_cache == 0.75
    assert record.last_match == 12345


def test_record_attempt_clears_last_match_when_no_match():
    record = RequestRepository.create_processing(
        ip_id=1,
        model_id=7,
        is_stream=False,
        user_agent="pytest",
    )
    record.last_match = 12345
    record.save(update_fields=["last_match"])

    RequestRepository.record_attempt(
        record,
        target_pod_ip="http://10.0.0.1:8000",
        attempt_count=1,
        prefix_cache=0.0,
        last_match=None,
    )

    record.refresh_from_db()

    assert record.last_match is None


def test_record_model_choosing_latency_persists_milliseconds():
    record = RequestRepository.create_processing(
        ip_id=1,
        model_id=7,
        is_stream=False,
        user_agent="pytest",
    )

    RequestRepository.record_model_choosing_latency(record, 123)

    record.refresh_from_db()
    assert record.model_choosing_latency == 123


def test_record_model_choosing_latency_clamps_negative_values():
    record = RequestRepository.create_processing(
        ip_id=1,
        model_id=7,
        is_stream=False,
        user_agent="pytest",
    )

    RequestRepository.record_model_choosing_latency(record, -5)

    record.refresh_from_db()
    assert record.model_choosing_latency == 0


def test_create_blocked_status_uses_rfc_phrase():
    record = RequestRepository.create_blocked(
        ip_id=1,
        model_id=7,
        is_stream=False,
        user_agent="pytest",
        status_code=429,
        fail_reason="concurrent limit exceeded",
    )

    assert record.status == "429 Too Many Requests"
    assert record.fail_reason == "concurrent limit exceeded"
    assert record.task_status == "failed"


def test_create_processing_and_blocked_persist_zone_with_yellow_default():
    green = RequestRepository.create_processing(
        ip_id=1, model_id=7, is_stream=False, user_agent="pytest", zone="GREEN",
    )
    default = RequestRepository.create_processing(
        ip_id=1, model_id=7, is_stream=False, user_agent="pytest",
    )
    blocked_green = RequestRepository.create_blocked(
        ip_id=1, model_id=7, is_stream=False, user_agent="pytest",
        status_code=403, fail_reason="denied", zone="GREEN",
    )
    blocked_default = RequestRepository.create_blocked(
        ip_id=1, model_id=7, is_stream=False, user_agent="pytest",
        status_code=403, fail_reason="denied",
    )

    green.refresh_from_db()
    default.refresh_from_db()
    assert green.zone == "GREEN"
    assert default.zone == "YELLOW"
    assert blocked_green.zone == "GREEN"
    assert blocked_default.zone == "YELLOW"


def test_finish_status_ignores_upstream_reason_text():
    record = RequestRepository.create_processing(ip_id=1, model_id=7, is_stream=False, user_agent="pytest")

    RequestRepository.finish(record, 502, "upstream timed out after retries: connection refused by 10.0.0.1:8000")

    record.refresh_from_db()
    assert record.status == "502 Bad Gateway"
    assert record.fail_reason == "upstream timed out after retries: connection refused by 10.0.0.1:8000"


def test_finish_status_success_clears_fail_reason():
    record = RequestRepository.create_processing(ip_id=1, model_id=7, is_stream=False, user_agent="pytest")

    RequestRepository.finish(record, 200, "OK", input_tokens=10, output_tokens=20)

    record.refresh_from_db()
    assert record.status == "200 OK"
    assert record.task_status == "success"
    assert record.fail_reason is None


def test_finish_success_note_marks_fail_reason_on_success():
    record = RequestRepository.create_processing(ip_id=1, model_id=7, is_stream=False, user_agent="pytest")

    RequestRepository.finish(record, 200, "OK", success_note="request body contains non-utf-8 bytes")

    record.refresh_from_db()
    assert record.task_status == "success"
    assert record.fail_reason == "request body contains non-utf-8 bytes"


def test_finish_persists_final_prefix_cache():
    record = RequestRepository.create_processing(ip_id=1, model_id=7, is_stream=False, user_agent="pytest")

    RequestRepository.finish(record, 200, "OK", input_tokens=10, output_tokens=20, final_prefix_cache=1920)

    record.refresh_from_db()
    assert record.input_token_cnt == 10
    assert record.output_token_cnt == 20
    assert record.final_prefix_cache == 1920


def test_finish_status_handles_client_closed_request():
    record = RequestRepository.create_processing(ip_id=1, model_id=7, is_stream=False, user_agent="pytest")

    RequestRepository.finish(record, 499, "Client Closed Request", task_status="agent_disconnected")

    record.refresh_from_db()
    assert record.status == "499 Client Closed Request"


def test_finish_persists_vllm_id_and_truncates_to_column_width():
    # Issue #383: the terminal write carries the response id (plain, or the
    # PD pair) and caps it at the column width like every other column.
    record = RequestRepository.create_processing(ip_id=1, model_id=7, is_stream=False, user_agent="pytest")
    RequestRepository.finish(record, 200, "OK", vllm_id="P: chatcmpl-p -- D: chatcmpl-d")
    record.refresh_from_db()
    assert record.vllm_id == "P: chatcmpl-p -- D: chatcmpl-d"

    long = RequestRepository.create_processing(ip_id=1, model_id=7, is_stream=False, user_agent="pytest")
    RequestRepository.finish(long, 200, "OK", vllm_id="x" * 300)
    long.refresh_from_db()
    assert len(long.vllm_id) == VLLM_ID_MAX_LENGTH == 200


def test_finish_without_vllm_id_keeps_the_prefill_leg_id():
    # A decode-leg failure finishes with no id of its own: the prefill id
    # written at prefill completion stays on the row (write-when-known).
    record = RequestRepository.create_processing(ip_id=1, model_id=7, is_stream=False, user_agent="pytest")
    RequestRepository.record_vllm_id(record, "P: chatcmpl-p")
    RequestRepository.finish(record, 504, "request timeout, please try again later")
    record.refresh_from_db()
    assert record.task_status == "failed"
    assert record.vllm_id == "P: chatcmpl-p"


def test_record_vllm_id_writes_when_known_and_ignores_empty():
    record = RequestRepository.create_processing(ip_id=1, model_id=7, is_stream=True, user_agent="pytest")
    RequestRepository.record_vllm_id(record, None)
    record.refresh_from_db()
    assert record.vllm_id is None

    RequestRepository.record_vllm_id(record, "chatcmpl-stream")
    record.refresh_from_db()
    assert record.vllm_id == "chatcmpl-stream"
    assert record.task_status == "processing"       # a mid-stream write, not a finish

    # a PD recompute round replaces the previous round's pair
    RequestRepository.record_vllm_id(record, "P: chatcmpl-p -- D: chatcmpl-d1")
    RequestRepository.record_vllm_id(record, "P: chatcmpl-p -- D: chatcmpl-d2")
    record.refresh_from_db()
    assert record.vllm_id == "P: chatcmpl-p -- D: chatcmpl-d2"


def test_ledger_record_prefill_persists_prefill_vllm_id_with_the_phase_columns():
    record = RequestRepository.create_processing(ip_id=1, model_id=7, is_stream=False, user_agent="pytest")
    saves = []
    original_save = record.save

    def spy_save(update_fields=None):
        saves.append(tuple(update_fields or ()))
        original_save(update_fields=update_fields)

    record.save = spy_save
    ledger = RequestLedger(record)

    ledger.record_prefill(Usage(11, 0, 3, reported=True), 42, ttft_ms=5, vllm_id="P: chatcmpl-p")
    record.refresh_from_db()
    assert record.vllm_id == "P: chatcmpl-p"
    assert record.input_token_cnt == 11 and record.final_prefix_cache == 3 and record.prefill_latency == 42
    # one write carries the phase columns and the id
    assert saves == [("task_status", "input_token_cnt", "final_prefix_cache", "prefill_latency", "ttft", "vllm_id")]

    # no id in the probe body: the column is not touched at all
    ledger.record_prefill(Usage(), 1)
    assert saves[-1] == ("task_status", "input_token_cnt", "final_prefix_cache", "prefill_latency")
    record.refresh_from_db()
    assert record.vllm_id == "P: chatcmpl-p"


def test_last_session_target_is_the_newest_dispatched_request_of_the_session():
    # Issue #381: the session's previous run, whatever its outcome, by
    # send_time then id — rows that never reached a server do not count.
    older = RequestRepository.create_processing(ip_id=1, model_id=7, is_stream=False, user_agent="pytest", session="s381")
    RequestRepository.record_attempt(older, target_pod_ip="http://10.0.0.1:8000", attempt_count=1)
    newer = RequestRepository.create_processing(ip_id=1, model_id=7, is_stream=False, user_agent="pytest", session="s381")
    RequestRepository.record_attempt(
        newer, target_pod_ip="P: http://10.0.0.2:8000 -- D: http://10.0.0.3:8000", attempt_count=1
    )
    # Newest row of the session, but still undispatched: the requesting one.
    RequestRepository.create_processing(ip_id=1, model_id=7, is_stream=False, user_agent="pytest", session="s381")
    # Another session never interferes.
    other = RequestRepository.create_processing(ip_id=1, model_id=7, is_stream=False, user_agent="pytest", session="other")
    RequestRepository.record_attempt(other, target_pod_ip="http://10.0.0.9:8000", attempt_count=1)

    assert RequestRepository.last_session_target("s381") == "P: http://10.0.0.2:8000 -- D: http://10.0.0.3:8000"
    assert RequestRepository.last_session_target("s381", exclude_request_id=newer.id) == "http://10.0.0.1:8000"
    assert RequestRepository.last_session_target("s381", exclude_request_id=older.id) == (
        "P: http://10.0.0.2:8000 -- D: http://10.0.0.3:8000"
    )
    assert RequestRepository.last_session_target("other") == "http://10.0.0.9:8000"
    assert RequestRepository.last_session_target("missing") is None
    assert RequestRepository.last_session_target(None) is None
    assert RequestRepository.last_session_target("") is None
