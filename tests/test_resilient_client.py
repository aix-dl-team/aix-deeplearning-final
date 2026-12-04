import sys
from pathlib import Path

import httpx
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from predict_resilient import predict


def test_lost_response_and_overload_retries_keep_one_key():
    keys, delays = [], []
    def handler(request):
        keys.append(request.headers["Idempotency-Key"])
        if len(keys) == 1:
            raise httpx.ReadTimeout("response lost", request=request)
        if len(keys) == 2:
            return httpx.Response(429, headers={"Retry-After": "3"})
        return httpx.Response(200, json={"merge_probability": .9165})
    with httpx.Client(base_url="http://test", transport=httpx.MockTransport(handler)) as client:
        response = predict(client, {}, "durable-key", sleep=delays.append, jitter=lambda: 0)
    assert response.status_code == 200
    assert keys == ["durable-key"] * 3
    assert delays == [1, 3]


@pytest.mark.parametrize("status", [400, 409, 413, 422])
def test_invalid_requests_are_not_retried(status):
    calls = []
    def handler(request):
        calls.append(request)
        return httpx.Response(status)
    with httpx.Client(base_url="http://test", transport=httpx.MockTransport(handler)) as client:
        with pytest.raises(httpx.HTTPStatusError):
            predict(client, {}, "key", sleep=lambda _: pytest.fail("unexpected retry"))
    assert len(calls) == 1


def test_failures_and_retry_after_are_bounded():
    calls, delays = [], []
    def handler(request):
        calls.append(request)
        return httpx.Response(503, headers={"Retry-After": "9999999999999999999999"})
    with httpx.Client(base_url="http://test", transport=httpx.MockTransport(handler)) as client:
        with pytest.raises(httpx.HTTPStatusError):
            predict(client, {}, "key", attempts=3, sleep=delays.append, jitter=lambda: 0)
    assert len(calls) == 3 and delays == [4, 4]


def test_connection_failures_stop_after_last_attempt():
    calls = []
    def handler(request):
        calls.append(request)
        raise httpx.ConnectError("server dead", request=request)
    with httpx.Client(base_url="http://test", transport=httpx.MockTransport(handler)) as client:
        with pytest.raises(httpx.ConnectError):
            predict(client, {}, "key", attempts=2, sleep=lambda _: None)
    assert len(calls) == 2
