import json
from router.forwarding.contracts import Usage
from router.forwarding.domain.usage import find_json_id, parse_json_usage, usage_and_id_from_json

def test_parse_json_usage_with_cached_tokens():
    content = json.dumps({
        "usage": {
            "prompt_tokens": 2006,
            "completion_tokens": 300,
            "total_tokens": 2306,
            "prompt_tokens_details": {
                "cached_tokens": 1920
            }
        }
    }).encode("utf-8")
    
    assert parse_json_usage(content) == (2006, 300, 1920)

def test_parse_json_usage_without_cached_tokens():
    content = json.dumps({
        "usage": {
            "prompt_tokens": 100,
            "completion_tokens": 50,
            "total_tokens": 150
        }
    }).encode("utf-8")
    
    assert parse_json_usage(content) == (100, 50, 0)

def test_parse_json_usage_invalid_json():
    assert parse_json_usage(b"invalid") == (0, 0, 0)

def test_parse_json_usage_missing_usage():
    assert parse_json_usage(b"{}") == (0, 0, 0)


# --------------------------------------------------------------------------
# The response id (issue #383): vllm-ascend's handle for the request.
# --------------------------------------------------------------------------

def test_find_json_id_reads_the_response_id():
    assert find_json_id(b'{"id":"chatcmpl-abc","choices":[]}') == "chatcmpl-abc"


def test_find_json_id_ignores_missing_empty_and_non_string_ids():
    # Error bodies carry no id; an absent or unusable id is None, never "".
    assert find_json_id(b'{"error":{"message":"boom"}}') is None
    assert find_json_id(b'{"id":""}') is None
    assert find_json_id(b'{"id":42}') is None
    assert find_json_id(b'{"id":null}') is None
    assert find_json_id(b"not json") is None
    assert find_json_id(b"[1, 2]") is None


def test_usage_and_id_from_json_parses_usage_and_id_from_one_body():
    body = json.dumps({
        "id": "chatcmpl-abc",
        "usage": {"prompt_tokens": 2006, "completion_tokens": 300, "prompt_tokens_details": {"cached_tokens": 1920}},
    }).encode("utf-8")
    usage, response_id = usage_and_id_from_json(body)
    assert response_id == "chatcmpl-abc"
    assert (usage.prompt_tokens, usage.completion_tokens, usage.cached_tokens, usage.reported) == (2006, 300, 1920, True)

    # usage absent is not a reported zero (issue #353); the id is still read
    usage, response_id = usage_and_id_from_json(b'{"id":"chatcmpl-abc"}')
    assert response_id == "chatcmpl-abc"
    assert usage == Usage()
    assert usage_and_id_from_json(b"not json") == (Usage(), None)
