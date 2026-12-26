import pytest

from router.forwarding.domain.usage import SseUsageAccumulator, find_sse_usage, usage_counts
from router.utils.sse import parse_sse_usage


def test_parse_sse_usage_returns_last_usage_event():
    raw = b"".join(
        [
            b'data: {"choices":[]}\n\n',
            b'data: {"usage":{"prompt_tokens":3,"completion_tokens":4}}\n\n',
            b'data: {"usage":{"prompt_tokens":5,"completion_tokens":6}}\n\n',
            b"data: [DONE]\n\n",
        ]
    )
    assert parse_sse_usage(raw) == (5, 6, 0)


def test_parse_sse_usage_with_cached_tokens():
    raw = b"".join(
        [
            b'data: {"usage":{"prompt_tokens":2006,"completion_tokens":300,"prompt_tokens_details":{"cached_tokens":1920}}}\n\n',
            b"data: [DONE]\n\n",
        ]
    )
    assert parse_sse_usage(raw) == (2006, 300, 1920)


def test_parse_sse_usage_ignores_invalid_json():
    assert parse_sse_usage("data: nope\n\ndata: [DONE]\n\n") == (0, 0, 0)


# --------------------------------------------------------------------------
# Incremental parser used by relay_sse (issue #378): must be byte-for-byte
# equivalent to find_sse_usage(b"".join(chunks)), for every possible split.
# --------------------------------------------------------------------------

_SSE_PAYLOADS = [
    # multiple usage frames: the last one wins
    b'data: {"choices":[]}\n\n'
    b'data: {"usage":{"prompt_tokens":3,"completion_tokens":4}}\n\n'
    b'data: {"usage":{"prompt_tokens":5,"completion_tokens":6}}\n\n'
    b'data: [DONE]\n\n',
    # CRLF and bare CR endings
    b'data: {"usage":{"prompt_tokens":7,"completion_tokens":8}}\r\n\r\n'
    b'data: {"usage":{"prompt_tokens":9,"completion_tokens":10}}\r\r'
    b'data: [DONE]\r\n\r\n',
    # cached tokens in the nested details object
    b'data: {"usage":{"prompt_tokens":2006,"completion_tokens":300,'
    b'"prompt_tokens_details":{"cached_tokens":1920}}}\n\n'
    b'data: [DONE]\n\n',
    # multibyte UTF-8 content around the usage frame
    'data: {"choices":[{"delta":{"content":"你好 🌍"}}]}\n\n'
    'data: {"usage":{"prompt_tokens":11,"completion_tokens":12}}\n\n'
    'data: [DONE]\n\n'.encode("utf-8"),
    # invalid JSON before the real usage frame
    b'data: nope\n\n'
    b'data: {"usage":{"prompt_tokens":13,"completion_tokens":14}}\n\n'
    b'data: [DONE]\n\n',
    # usage frame is the last line and has no trailing newline
    b'data: {"usage":{"prompt_tokens":15,"completion_tokens":16}}',
    # no usage at all
    b'data: {"choices":[{"delta":{"content":"x"}}]}\n\ndata: [DONE]\n\n',
    # leading/trailing whitespace around the data: line
    b'  data: {"usage":{"prompt_tokens":17,"completion_tokens":18}}  \n\n',
    # empty keep-alive chunks interleaved
    b'' + b'data: {"usage":{"prompt_tokens":19,"completion_tokens":20}}\n\n' + b'',
]


@pytest.mark.parametrize("payload", _SSE_PAYLOADS)
def test_incremental_usage_matches_join_at_every_split(payload):
    expected = find_sse_usage(payload)
    for split in range(len(payload) + 1):
        accumulator = SseUsageAccumulator()
        accumulator.feed(payload[:split])
        accumulator.feed(payload[split:])
        assert accumulator.flush() == expected


@pytest.mark.parametrize("payload", _SSE_PAYLOADS)
def test_incremental_usage_matches_join_byte_by_byte(payload):
    expected = find_sse_usage(payload)
    accumulator = SseUsageAccumulator()
    for byte in payload:
        accumulator.feed(bytes([byte]))
    assert accumulator.flush() == expected


def test_incremental_usage_matches_parse_sse_usage_counts():
    payload = (
        b'data: {"usage":{"prompt_tokens":21,"completion_tokens":22,'
        b'"prompt_tokens_details":{"cached_tokens":23}}}\n\n'
        b'data: [DONE]\n\n'
    )
    accumulator = SseUsageAccumulator()
    accumulator.feed(payload)
    assert usage_counts(accumulator.flush()) == parse_sse_usage(payload) == (21, 22, 23)


# --------------------------------------------------------------------------
# The response id (issue #383): the first data: frame carrying an ``id``
# names the stream, whatever split the chunks arrive in and whatever happens
# to the stream afterwards.
# --------------------------------------------------------------------------

def test_accumulator_keeps_the_first_response_id():
    accumulator = SseUsageAccumulator()
    accumulator.feed(
        b'data: {"id":"chatcmpl-first","choices":[{"delta":{"content":"a"}}]}\n\n'
        b'data: {"id":"chatcmpl-second","choices":[{"delta":{"content":"b"}}]}\n\n'
        b'data: {"id":"chatcmpl-second","choices":[],"usage":{"prompt_tokens":1,"completion_tokens":2}}\n\n'
        b'data: [DONE]\n\n'
    )
    assert accumulator.response_id == "chatcmpl-first"
    assert usage_counts(accumulator.flush()) == (1, 2, 0)


def test_accumulator_response_id_is_known_once_its_line_completes_across_chunks():
    frame = b'data: {"id":"chatcmpl-split","choices":[]}\n\n'
    head, tail = frame[:frame.index(b"\n")], frame[frame.index(b"\n"):]   # the line's end starts the tail
    accumulator = SseUsageAccumulator()
    for byte in head:
        accumulator.feed(bytes([byte]))
    assert accumulator.response_id is None          # the data: line is still incomplete
    accumulator.feed(tail)
    assert accumulator.response_id == "chatcmpl-split"
    assert accumulator.usage is None                 # nothing terminal happened yet
    assert accumulator.flush() is None
    assert accumulator.response_id == "chatcmpl-split"


def test_accumulator_response_id_none_without_a_usable_id():
    accumulator = SseUsageAccumulator()
    accumulator.feed(b'data: {"choices":[{"delta":{"content":"x"}}]}\n\ndata: [DONE]\n\n')
    assert accumulator.response_id is None
    accumulator = SseUsageAccumulator()
    accumulator.feed(b'data: {"id":""}\n\ndata: {"id":7}\n\n')
    assert accumulator.response_id is None
    accumulator = SseUsageAccumulator()
    accumulator.feed(b'data: nope\n\ndata: {"id":"chatcmpl-after-garbage"}\n\n')
    assert accumulator.response_id == "chatcmpl-after-garbage"


def test_accumulator_detects_generation_done_from_finish_reason_or_done_sentinel():
    """Issue #390: the relay needs to know when the model finished — a choice
    with a non-null finish_reason or the [DONE] sentinel — even when the frame
    is split across chunks."""
    accumulator = SseUsageAccumulator()
    accumulator.feed(b'data: {"choices":[{"delta":{"content":"a"},"finish_reason":null}]}\n\n')
    assert accumulator.generation_done is False
    accumulator.feed(b'data: {"choices":[{"delta":{},"finish_r')
    assert accumulator.generation_done is False
    accumulator.feed(b'eason":"stop"}]}\n\n')
    assert accumulator.finish_reason_seen is True
    assert accumulator.done_seen is False and accumulator.generation_done is True
    accumulator.feed(b"data: [DONE]\n\n")
    assert accumulator.done_seen is True
    assert accumulator.flush() is None


def test_accumulator_done_sentinel_alone_marks_generation_done():
    accumulator = SseUsageAccumulator()
    accumulator.feed(b"data: [DONE]\n\n")
    assert accumulator.generation_done and accumulator.done_seen
    assert accumulator.finish_reason_seen is False
    assert accumulator.flush() is None
